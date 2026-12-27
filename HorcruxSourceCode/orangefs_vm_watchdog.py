#!/usr/bin/env python3
"""OrangeFS backend and CLI entrypoint for the host VM watchdog.

Generic VM detection/restart/SSH/recovery state-machine code lives in
``vm_watchdog_core.py``.  This module supplies only the OrangeFS-specific
pieces for the single-host 3-server / 3-``pvfs2fuse`` topology:

* the ``campaign`` configuration schema and strict validation;
* the 24 positional arguments consumed by ``orangefs_vm_guest_recover.sh``;
* the recovery-script path and the CLI entrypoint.

See ``docs/horcrux-vm-watchdog.md`` and ``restore/ORANGEFS_CAMPAIGN.md``.
"""
from __future__ import annotations

import ipaddress
import os
import posixpath
import re
from dataclasses import dataclass
from typing import Any, Optional, Sequence, Tuple

import vm_watchdog_core as core


CAMPAIGN_FIELDS = (
    "run_dir",
    "feedback_dir",
    "fuzzer_config",
    "mounts",
    "fifos",
    "servers",
    "port",
    "fs_name",
    "server_root",
    "server_bin",
    "fuse_bin",
    "top_marker",
    "segment_sec",
    "total_fuzz_sec",
    "hard_mount_age_sec",
    "stall_timeout_sec",
    "fuzz_checkpoint_interval_sec",
    "recover_reset_ucov",
)

# SysV ucov shmids do not survive a VM crash reboot, so VM watchdog configs
# must permit resetting ucov pools on recovery ("never" would deadlock when
# recovery_pending.json exists across a reboot).
VALID_RESET_UCOV = ("on-ucov-failure", "always")

RESERVED_UCOV_PATHS = (
    "/root/horcrux-ucov-pool.json",
    "/root/areas",
    "/root/areas-collect",
)


@dataclass(frozen=True)
class OrangefsCampaignConfig:
    run_dir: str
    feedback_dir: str
    fuzzer_config: str
    mounts: Tuple[str, str, str]
    fifos: Tuple[str, str, str]
    servers: Tuple[str, str, str]
    port: int
    fs_name: str
    server_root: str
    server_bin: str
    fuse_bin: str
    top_marker: str
    segment_sec: str
    total_fuzz_sec: str
    hard_mount_age_sec: float
    stall_timeout_sec: float
    fuzz_checkpoint_interval_sec: float
    recover_reset_ucov: str


@dataclass(frozen=True)
class OrangefsWatchdogConfig(core.VmWatchdogConfig):
    campaign: OrangefsCampaignConfig


def _nonroot_abs_path(value: Any, field: str) -> str:
    path = core.abs_path(value, field)
    if "<FILL_" in path:
        raise core.ConfigError("%s still contains a <FILL_...> placeholder" %
                               field)
    if posixpath.normpath(path) == "/":
        raise core.ConfigError("%s must not be /" % field)
    return posixpath.normpath(path)


def _three_distinct_nonroot_paths(value: Any,
                                  field: str) -> Tuple[str, str, str]:
    if not isinstance(value, list) or len(value) != 3:
        raise core.ConfigError("%s must be a list of 3 absolute paths" % field)
    paths = tuple(
        _nonroot_abs_path(item, "%s[%d]" % (field, idx))
        for idx, item in enumerate(value))
    if len(set(paths)) != 3:
        raise core.ConfigError("%s must contain 3 distinct paths" % field)
    return paths  # type: ignore[return-value]


def _paths_overlap(a: str, b: str) -> bool:
    a_norm = posixpath.normpath(a)
    b_norm = posixpath.normpath(b)
    return (a_norm == b_norm or
            a_norm.startswith(b_norm.rstrip("/") + "/") or
            b_norm.startswith(a_norm.rstrip("/") + "/"))


def _three_distinct_ipv4s(value: Any, field: str) -> Tuple[str, str, str]:
    if not isinstance(value, list) or len(value) != 3:
        raise core.ConfigError("%s must be a list of 3 IPv4 addresses" % field)
    out = []
    for idx, item in enumerate(value):
        text = core.plain_string(item, "%s[%d]" % (field, idx))
        if "<FILL_" in text:
            raise core.ConfigError("%s[%d] contains a placeholder" % (field, idx))
        try:
            addr = ipaddress.IPv4Address(text)
        except ValueError as exc:
            raise core.ConfigError(
                "%s[%d] must be a valid IPv4 address: %r" %
                (field, idx, text)) from exc
        out.append(str(addr))
    if len(set(out)) != 3:
        raise core.ConfigError("%s must contain 3 distinct IPv4 addresses" % field)
    return tuple(out)  # type: ignore[return-value]


def _validate_duration_token(value: Any, field: str, *,
                             allow_zero: bool = False) -> Tuple[str, int]:
    text = core.plain_string(value, field)
    if "<FILL_" in text:
        raise core.ConfigError("%s still contains a <FILL_...> placeholder" %
                               field)
    if not text.strip() or text != text.strip() or \
            any(ch.isspace() for ch in text) or text.startswith("-"):
        raise core.ConfigError(
            "invalid duration %s=%r" % (field, text))
    try:
        from config import parse_duration
    except ImportError as exc:
        raise core.ConfigError(
            "%s: cannot import config.parse_duration; keep "
            "HorcruxSourceCode/config.py alongside orangefs_vm_watchdog.py: %s"
            % (field, exc)) from exc
    try:
        seconds = parse_duration(text)
    except Exception as exc:
        raise core.ConfigError("invalid duration %s=%r: %s" %
                               (field, text, exc)) from exc
    if seconds < 0 or (seconds == 0 and not allow_zero):
        raise core.ConfigError(
            "%s must be %s" % (field, "non-negative" if allow_zero
                               else "a positive duration"))
    return text, seconds


def _number_arg(value: Any) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return str(number)


def _parse_orangefs_campaign(raw: Any) -> OrangefsCampaignConfig:
    obj = core.require_object(raw, "campaign")
    core.require_exact_fields(obj, CAMPAIGN_FIELDS, CAMPAIGN_FIELDS, "campaign")

    run_dir = _nonroot_abs_path(obj["run_dir"], "campaign.run_dir")
    feedback_dir = _nonroot_abs_path(
        obj["feedback_dir"], "campaign.feedback_dir")
    fuzzer_config = _nonroot_abs_path(
        obj["fuzzer_config"], "campaign.fuzzer_config")
    mounts = _three_distinct_nonroot_paths(obj["mounts"], "campaign.mounts")
    for m in mounts:
        if any(ch.isspace() for ch in m):
            raise core.ConfigError(
                "campaign.mounts entry must not contain whitespace: %r" % (m,))
    fifos = _three_distinct_nonroot_paths(obj["fifos"], "campaign.fifos")
    servers = _three_distinct_ipv4s(obj["servers"], "campaign.servers")

    port = core.integer(obj["port"], "campaign.port", minimum=1, maximum=65535)

    fs_name = core.plain_string(obj["fs_name"], "campaign.fs_name")
    if "<FILL_" in fs_name or fs_name.startswith("-") or \
            fs_name in (".", "..") or \
            not re.match(r"^[A-Za-z0-9._-]+$", fs_name):
        raise core.ConfigError(
            "campaign.fs_name must be a valid filesystem name: %r" %
            (fs_name,))

    server_root = _nonroot_abs_path(obj["server_root"], "campaign.server_root")
    server_bin = _nonroot_abs_path(obj["server_bin"], "campaign.server_bin")
    fuse_bin = _nonroot_abs_path(obj["fuse_bin"], "campaign.fuse_bin")

    top_marker = core.plain_string(obj["top_marker"], "campaign.top_marker")
    if "<FILL_" in top_marker or "/" in top_marker or \
            top_marker in (".", "..") or top_marker.startswith("-") or \
            any(ch.isspace() for ch in top_marker):
        raise core.ConfigError(
            "campaign.top_marker must be a single path component: %r" %
            (top_marker,))

    segment_text, segment_sec = _validate_duration_token(
        obj["segment_sec"], "campaign.segment_sec", allow_zero=False)
    total_text, _ = _validate_duration_token(
        obj["total_fuzz_sec"], "campaign.total_fuzz_sec", allow_zero=True)
    hard_age = core.number(
        obj["hard_mount_age_sec"], "campaign.hard_mount_age_sec", minimum=0.0)
    if hard_age > 0 and segment_sec >= hard_age:
        raise core.ConfigError(
            "campaign.segment_sec (%d) must be strictly below "
            "hard_mount_age_sec (%.1f)" % (segment_sec, hard_age))
    stall_sec = core.number(
        obj["stall_timeout_sec"], "campaign.stall_timeout_sec", minimum=0.0)
    ckpt_sec = core.number(
        obj["fuzz_checkpoint_interval_sec"],
        "campaign.fuzz_checkpoint_interval_sec", minimum=0.0)

    reset_ucov = core.plain_string(
        obj["recover_reset_ucov"], "campaign.recover_reset_ucov")
    if reset_ucov not in VALID_RESET_UCOV:
        raise core.ConfigError(
            "campaign.recover_reset_ucov must be one of %s "
            "(SysV ucov shmids do not survive VM reboot)" %
            ", ".join(VALID_RESET_UCOV))

    for i in range(3):
        for j in range(i + 1, 3):
            if _paths_overlap(mounts[i], mounts[j]):
                raise core.ConfigError(
                    "campaign.mounts[%d] overlaps mounts[%d]" % (i, j))
            if _paths_overlap(fifos[i], fifos[j]):
                raise core.ConfigError(
                    "campaign.fifos[%d] overlaps fifos[%d]" % (i, j))
    disjoint = list(mounts) + [server_root]
    for m in mounts:
        if _paths_overlap(m, server_root):
            raise core.ConfigError(
                "campaign.mounts entry %s overlaps server_root %s" %
                (m, server_root))
        for res in RESERVED_UCOV_PATHS:
            if _paths_overlap(m, res):
                raise core.ConfigError(
                    "campaign.mounts entry %s overlaps reserved ucov path %s" %
                    (m, res))
    for res in RESERVED_UCOV_PATHS:
        if _paths_overlap(server_root, res):
            raise core.ConfigError(
                "campaign.server_root (%s) overlaps reserved ucov path %s" %
                (server_root, res))
    for fifo in fifos:
        for d in disjoint:
            if _paths_overlap(fifo, d):
                raise core.ConfigError(
                    "campaign.fifos entry %s overlaps %s" % (fifo, d))
        for res in RESERVED_UCOV_PATHS:
            if _paths_overlap(fifo, res):
                raise core.ConfigError(
                    "campaign.fifos entry %s overlaps reserved ucov path %s" %
                    (fifo, res))
    for label, path in (
            ("campaign.run_dir", run_dir),
            ("campaign.feedback_dir", feedback_dir),
            ("campaign.fuzzer_config", fuzzer_config)):
        for d in disjoint + list(fifos) + list(RESERVED_UCOV_PATHS):
            if _paths_overlap(path, d):
                raise core.ConfigError("%s (%s) overlaps %s" % (label, path, d))

    return OrangefsCampaignConfig(
        run_dir=run_dir,
        feedback_dir=feedback_dir,
        fuzzer_config=fuzzer_config,
        mounts=mounts,
        fifos=fifos,
        servers=servers,
        port=port,
        fs_name=fs_name,
        server_root=server_root,
        server_bin=server_bin,
        fuse_bin=fuse_bin,
        top_marker=top_marker,
        segment_sec=segment_text,
        total_fuzz_sec=total_text,
        hard_mount_age_sec=hard_age,
        stall_timeout_sec=stall_sec,
        fuzz_checkpoint_interval_sec=ckpt_sec,
        recover_reset_ucov=reset_ucov,
    )


def parse_orangefs_config_payload(payload: Any) -> OrangefsWatchdogConfig:
    common_cfg, extra = core.parse_common_config(
        payload, required_extra_fields=("campaign",))
    campaign = _parse_orangefs_campaign(extra["campaign"])
    return OrangefsWatchdogConfig(
        name=common_cfg.name,
        host_log_dir=common_cfg.host_log_dir,
        qemu=common_cfg.qemu,
        ssh=common_cfg.ssh,
        probe=common_cfg.probe,
        recovery=common_cfg.recovery,
        campaign=campaign,
    )


def load_orangefs_config(path: str) -> OrangefsWatchdogConfig:
    return parse_orangefs_config_payload(core.read_config_payload(path))


def build_orangefs_recovery_invocation(
    config: core.VmWatchdogConfig,
    *,
    script_dir: Optional[str] = None,
) -> core.RecoveryInvocation:
    if not isinstance(config, OrangefsWatchdogConfig):
        raise core.ConfigError("expected OrangefsWatchdogConfig")
    c = config.campaign
    base_dir = script_dir if script_dir is not None else \
        os.path.dirname(os.path.abspath(__file__))
    script_path = os.path.join(base_dir, "orangefs_vm_guest_recover.sh")
    args = (
        c.run_dir,
        c.feedback_dir,
        c.fuzzer_config,
        c.top_marker,
        c.fs_name,
        str(c.port),
        c.server_root,
        c.server_bin,
        c.fuse_bin,
        c.segment_sec,
        c.total_fuzz_sec,
        _number_arg(c.hard_mount_age_sec),
        _number_arg(c.stall_timeout_sec),
        _number_arg(c.fuzz_checkpoint_interval_sec),
        c.recover_reset_ucov,
        c.mounts[0],
        c.mounts[1],
        c.mounts[2],
        c.fifos[0],
        c.fifos[1],
        c.fifos[2],
        c.servers[0],
        c.servers[1],
        c.servers[2],
    )
    return core.RecoveryInvocation(script_path=script_path, args=args)


def main(argv: Optional[Sequence[str]] = None) -> int:
    return core.run_cli(
        argv,
        description="Host-side VM crash/hang watchdog for OrangeFS Horcrux fuzzing",
        load_config_fn=load_orangefs_config,
        recovery_builder=build_orangefs_recovery_invocation,
    )


if __name__ == "__main__":
    raise SystemExit(main())
