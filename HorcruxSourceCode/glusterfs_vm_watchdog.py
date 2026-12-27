#!/usr/bin/env python3
"""GlusterFS backend and CLI entrypoint for the host VM watchdog.

Generic VM detection/restart/SSH/recovery state-machine code lives in
``vm_watchdog_core.py``.  This module supplies only the GlusterFS-specific
pieces for the single-host 1-glusterd / 3-brick / 3-FUSE topology:

* the ``campaign`` configuration schema and strict validation;
* the 17 positional arguments consumed by ``glusterfs_vm_guest_recover.sh``;
* the recovery-script path and the CLI entrypoint.

See ``docs/horcrux-vm-watchdog.md`` and ``restore/GLUSTERFS_CAMPAIGN.md``.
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
    "setup_server",
    "setup_volume",
    "top_marker",
    "segment_sec",
    "total_fuzz_sec",
    "hard_mount_age_sec",
    "health_interval_sec",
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
class GlusterfsCampaignConfig:
    run_dir: str
    feedback_dir: str
    fuzzer_config: str
    mounts: Tuple[str, str, str]
    fifos: Tuple[str, str, str]
    setup_server: str
    setup_volume: str
    top_marker: str
    segment_sec: str
    total_fuzz_sec: str
    hard_mount_age_sec: float
    health_interval_sec: float
    recover_reset_ucov: str


@dataclass(frozen=True)
class GlusterfsWatchdogConfig(core.VmWatchdogConfig):
    campaign: GlusterfsCampaignConfig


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


def _validate_setup_server(value: Any, field: str) -> str:
    text = core.plain_string(value, field)
    if "<FILL_" in text:
        raise core.ConfigError("%s still contains a <FILL_...> placeholder" %
                               field)
    if any(ch.isspace() for ch in text) or "/" in text or ":" in text:
        raise core.ConfigError(
            "%s must be a host or IPv4 address without '/', ':' or whitespace: %r"
            % (field, text))
    if re.match(r"^[0-9.]+$", text):
        try:
            return str(ipaddress.IPv4Address(text))
        except ValueError as exc:
            raise core.ConfigError(
                "%s must be a valid IPv4 address: %r" % (field, text)) from exc
    labels = text.split(".")
    if not labels or any(
            not re.match(r"^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?$", label)
            for label in labels):
        raise core.ConfigError(
            "%s must be a valid hostname or IPv4 address: %r" % (field, text))
    return text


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
            "HorcruxSourceCode/config.py alongside glusterfs_vm_watchdog.py: %s"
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


def _parse_glusterfs_campaign(raw: Any) -> GlusterfsCampaignConfig:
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

    setup_server = _validate_setup_server(
        obj["setup_server"], "campaign.setup_server")

    setup_volume = core.plain_string(
        obj["setup_volume"], "campaign.setup_volume")
    if "<FILL_" in setup_volume or setup_volume.startswith("-") or \
            setup_volume in (".", "..") or \
            not re.match(r"^[A-Za-z0-9._-]+$", setup_volume):
        raise core.ConfigError(
            "campaign.setup_volume must be a valid volume name: %r" %
            (setup_volume,))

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

    # run_glusterfs_campaign.py requires 0 < segment_sec < hard_mount_age_sec < 600
    # to stay safely under GlusterFS's 600s ASan/synctask idle-worker CHECK.
    hard_age = core.number(
        obj["hard_mount_age_sec"], "campaign.hard_mount_age_sec", minimum=0.0)
    if hard_age <= 0 or hard_age >= 600:
        raise core.ConfigError(
            "campaign.hard_mount_age_sec (%.1f) must be > 0 and < 600" %
            hard_age)
    if segment_sec >= hard_age:
        raise core.ConfigError(
            "campaign.segment_sec (%d) must be strictly below "
            "hard_mount_age_sec (%.1f)" % (segment_sec, hard_age))

    health_interval = core.number(
        obj["health_interval_sec"], "campaign.health_interval_sec", minimum=0.0)
    if health_interval <= 0:
        raise core.ConfigError("campaign.health_interval_sec must be > 0")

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
    for m in mounts:
        for res in RESERVED_UCOV_PATHS:
            if _paths_overlap(m, res):
                raise core.ConfigError(
                    "campaign.mounts entry %s overlaps reserved ucov path %s" %
                    (m, res))
    for fifo in fifos:
        for m in mounts:
            if _paths_overlap(fifo, m):
                raise core.ConfigError(
                    "campaign.fifos entry %s overlaps mount %s" % (fifo, m))
        for res in RESERVED_UCOV_PATHS:
            if _paths_overlap(fifo, res):
                raise core.ConfigError(
                    "campaign.fifos entry %s overlaps reserved ucov path %s" %
                    (fifo, res))
    for label, path in (
            ("campaign.run_dir", run_dir),
            ("campaign.feedback_dir", feedback_dir),
            ("campaign.fuzzer_config", fuzzer_config)):
        for other in list(mounts) + list(fifos) + list(RESERVED_UCOV_PATHS):
            if _paths_overlap(path, other):
                raise core.ConfigError(
                    "%s (%s) overlaps %s" % (label, path, other))

    return GlusterfsCampaignConfig(
        run_dir=run_dir,
        feedback_dir=feedback_dir,
        fuzzer_config=fuzzer_config,
        mounts=mounts,
        fifos=fifos,
        setup_server=setup_server,
        setup_volume=setup_volume,
        top_marker=top_marker,
        segment_sec=segment_text,
        total_fuzz_sec=total_text,
        hard_mount_age_sec=hard_age,
        health_interval_sec=health_interval,
        recover_reset_ucov=reset_ucov,
    )


def parse_glusterfs_config_payload(payload: Any) -> GlusterfsWatchdogConfig:
    common_cfg, extra = core.parse_common_config(
        payload, required_extra_fields=("campaign",))
    campaign = _parse_glusterfs_campaign(extra["campaign"])
    return GlusterfsWatchdogConfig(
        name=common_cfg.name,
        host_log_dir=common_cfg.host_log_dir,
        qemu=common_cfg.qemu,
        ssh=common_cfg.ssh,
        probe=common_cfg.probe,
        recovery=common_cfg.recovery,
        campaign=campaign,
    )


def load_glusterfs_config(path: str) -> GlusterfsWatchdogConfig:
    return parse_glusterfs_config_payload(core.read_config_payload(path))


def build_glusterfs_recovery_invocation(
    config: core.VmWatchdogConfig,
    *,
    script_dir: Optional[str] = None,
) -> core.RecoveryInvocation:
    if not isinstance(config, GlusterfsWatchdogConfig):
        raise core.ConfigError("expected GlusterfsWatchdogConfig")
    c = config.campaign
    base_dir = script_dir if script_dir is not None else \
        os.path.dirname(os.path.abspath(__file__))
    script_path = os.path.join(base_dir, "glusterfs_vm_guest_recover.sh")
    args = (
        c.run_dir,
        c.feedback_dir,
        c.fuzzer_config,
        c.top_marker,
        c.setup_server,
        c.setup_volume,
        c.segment_sec,
        c.total_fuzz_sec,
        _number_arg(c.hard_mount_age_sec),
        _number_arg(c.health_interval_sec),
        c.recover_reset_ucov,
        c.mounts[0],
        c.mounts[1],
        c.mounts[2],
        c.fifos[0],
        c.fifos[1],
        c.fifos[2],
    )
    return core.RecoveryInvocation(script_path=script_path, args=args)


def main(argv: Optional[Sequence[str]] = None) -> int:
    return core.run_cli(
        argv,
        description="Host-side VM crash/hang watchdog for GlusterFS Horcrux fuzzing",
        load_config_fn=load_glusterfs_config,
        recovery_builder=build_glusterfs_recovery_invocation,
    )


if __name__ == "__main__":
    raise SystemExit(main())
