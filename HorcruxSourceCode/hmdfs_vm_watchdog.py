#!/usr/bin/env python3
"""HMDFS backend and CLI entrypoint for the host VM watchdog.

Generic VM detection/restart/SSH/recovery state-machine code lives in
``vm_watchdog_core.py``.  This module supplies only the HMDFS-specific pieces
for the single-host three-source / three-``hmdfs_agent_local3`` topology:

* the ``campaign`` configuration schema and strict validation;
* the 29 positional arguments consumed by ``hmdfs_vm_guest_recover.sh``;
* the recovery-script path and the CLI entrypoint.

See ``docs/horcrux-vm-watchdog.md`` and ``restore/HMDFS_CAMPAIGN.md`` for the
full runbook and contract.
"""
from __future__ import annotations

import argparse
import ipaddress
import os
import posixpath
from dataclasses import dataclass
from typing import Any, List, Optional, Sequence, Tuple

import vm_watchdog_core as core


CAMPAIGN_FIELDS = (
    "run_dir",
    "feedback_dir",
    "fuzzer_config",
    "mounts",
    "sources",
    "caches",
    "baselines",
    "agent_logs",
    "agent_bin",
    "agent_pattern",
    "cids",
    "init_ip",
    "base_port",
    "top_marker",
    "segment_sec",
    "total_fuzz_sec",
    "hard_mount_age_sec",
    "stall_timeout_sec",
    "fuzz_checkpoint_interval_sec",
)


@dataclass(frozen=True)
class HmdfsCampaignConfig:
    run_dir: str
    feedback_dir: str
    fuzzer_config: str
    mounts: Tuple[str, str, str]
    sources: Tuple[str, str, str]
    caches: Tuple[str, str, str]
    baselines: Tuple[str, str, str]
    agent_logs: Tuple[str, str, str]
    agent_bin: str
    agent_pattern: str
    cids: Tuple[str, str, str]
    init_ip: str
    base_port: int
    top_marker: str
    segment_sec: str
    total_fuzz_sec: str
    hard_mount_age_sec: float
    stall_timeout_sec: float
    fuzz_checkpoint_interval_sec: float


@dataclass(frozen=True)
class HmdfsWatchdogConfig(core.VmWatchdogConfig):
    campaign: HmdfsCampaignConfig


def _nonroot_abs_path(value: Any, field: str) -> str:
    path = core.abs_path(value, field)
    if "<FILL_" in path:
        raise core.ConfigError("%s still contains a <FILL_...> placeholder" %
                               field)
    if posixpath.normpath(path) == "/":
        raise core.ConfigError("%s must not be /" % field)
    return path


def _three_distinct_nonroot_paths(value: Any,
                                  field: str) -> Tuple[str, str, str]:
    if not isinstance(value, list) or len(value) != 3:
        raise core.ConfigError("%s must be an array of exactly 3 paths" %
                               field)
    items = tuple(_nonroot_abs_path(item, "%s[%d]" % (field, index))
                  for index, item in enumerate(value))
    if len(set(items)) != 3:
        raise core.ConfigError("%s values must be distinct" % field)
    return items  # type: ignore[return-value]


def _parse_cids(value: Any, field: str) -> Tuple[str, str, str]:
    items = core.three_distinct_strings(value, field)
    for index, cid in enumerate(items):
        if "<FILL_" in cid:
            raise core.ConfigError(
                "%s[%d] still contains a <FILL_...> placeholder" %
                (field, index))
        if ";" in cid or "/" in cid or any(ch.isspace() for ch in cid) or \
                cid in (".", ".."):
            raise core.ConfigError(
                "%s[%d] has invalid characters: %r" % (field, index, cid))
    return items


def _parse_ipv4(value: Any, field: str) -> str:
    text = core.plain_string(value, field)
    try:
        parsed = ipaddress.IPv4Address(text)
    except ValueError as exc:
        raise core.ConfigError("%s must be a valid IPv4 address: %r" %
                               (field, text)) from exc
    return str(parsed)


def _parse_duration_seconds(text: str, field: str) -> int:
    try:
        from config import parse_duration
    except ImportError as exc:
        raise core.ConfigError(
            "%s: cannot import config.parse_duration; keep "
            "HorcruxSourceCode/config.py alongside hmdfs_vm_watchdog.py: %s" %
            (field, exc)) from exc
    try:
        return parse_duration(text)
    except (argparse.ArgumentTypeError, OverflowError, ValueError,
            TypeError) as exc:
        raise core.ConfigError("%s: %s" % (field, exc)) from exc


def _duration_field(value: Any, field: str, *, allow_zero: bool = False) -> int:
    text = core.plain_string(value, field)
    seconds = _parse_duration_seconds(text, field)
    if seconds < 0:
        raise core.ConfigError("%s must be >= 0" % field)
    if seconds == 0 and not allow_zero:
        raise core.ConfigError("%s must be positive" % field)
    return seconds


def parse_campaign_config(value: Any) -> HmdfsCampaignConfig:
    cobj = core.require_object(value, "campaign")
    core.require_exact_fields(cobj, CAMPAIGN_FIELDS, CAMPAIGN_FIELDS,
                              "campaign")

    run_dir = _nonroot_abs_path(cobj["run_dir"], "campaign.run_dir")
    feedback_dir = _nonroot_abs_path(cobj["feedback_dir"],
                                     "campaign.feedback_dir")
    fuzzer_config = _nonroot_abs_path(cobj["fuzzer_config"],
                                      "campaign.fuzzer_config")

    mounts = _three_distinct_nonroot_paths(cobj["mounts"], "campaign.mounts")
    sources = _three_distinct_nonroot_paths(cobj["sources"],
                                            "campaign.sources")
    caches = _three_distinct_nonroot_paths(cobj["caches"], "campaign.caches")
    baselines = _three_distinct_nonroot_paths(cobj["baselines"],
                                              "campaign.baselines")
    agent_logs = _three_distinct_nonroot_paths(cobj["agent_logs"],
                                               "campaign.agent_logs")

    disjoint: List[Tuple[str, str]] = []
    for label, group in (
        ("campaign.mounts", mounts),
        ("campaign.sources", sources),
        ("campaign.caches", caches),
        ("campaign.baselines", baselines),
    ):
        for index, path in enumerate(group):
            disjoint.append(("%s[%d]" % (label, index), path))
    for i in range(len(disjoint)):
        label_a, path_a = disjoint[i]
        for j in range(i + 1, len(disjoint)):
            label_b, path_b = disjoint[j]
            if core.path_within(path_a, path_b) or \
                    core.path_within(path_b, path_a):
                raise core.ConfigError(
                    "%s and %s must not contain each other" %
                    (label_a, label_b))

    protected: List[Tuple[str, str]] = []
    for label, group in (
        ("campaign.mounts", mounts),
        ("campaign.sources", sources),
        ("campaign.baselines", baselines),
    ):
        for index, path in enumerate(group):
            protected.append(("%s[%d]" % (label, index), path))
    for index, log_path in enumerate(agent_logs):
        for label, path in protected:
            if core.path_within(path, log_path) or \
                    core.path_within(log_path, path):
                raise core.ConfigError(
                    "campaign.agent_logs[%d] and %s must not contain each other"
                    % (index, label))
    for field_name, target in (("campaign.run_dir", run_dir),
                               ("campaign.feedback_dir", feedback_dir)):
        for label, path in protected:
            if core.path_within(path, target) or \
                    core.path_within(target, path):
                raise core.ConfigError(
                    "%s and %s must not contain each other" %
                    (field_name, label))

    agent_bin = _nonroot_abs_path(cobj["agent_bin"], "campaign.agent_bin")
    if "local3" not in posixpath.basename(agent_bin):
        raise core.ConfigError(
            "campaign.agent_bin basename must contain 'local3': %s" %
            agent_bin)
    agent_pattern = core.plain_string(cobj["agent_pattern"],
                                      "campaign.agent_pattern")
    if "<FILL_" in agent_pattern or "local3" not in agent_pattern:
        raise core.ConfigError(
            "campaign.agent_pattern must contain 'local3': %r" %
            agent_pattern)
    if any(ch.isspace() for ch in agent_pattern):
        raise core.ConfigError(
            "campaign.agent_pattern must not contain whitespace")

    cids = _parse_cids(cobj["cids"], "campaign.cids")
    init_ip = _parse_ipv4(cobj["init_ip"], "campaign.init_ip")
    base_port = core.integer(cobj["base_port"], "campaign.base_port",
                             minimum=1, maximum=65533)

    top_marker = core.plain_string(cobj["top_marker"], "campaign.top_marker")
    if "/" in top_marker or top_marker in (".", ".."):
        raise core.ConfigError(
            "campaign.top_marker must be a single path component")

    segment_sec = core.plain_string(cobj["segment_sec"],
                                    "campaign.segment_sec")
    total_fuzz_sec = core.plain_string(cobj["total_fuzz_sec"],
                                       "campaign.total_fuzz_sec")
    segment_seconds = _duration_field(segment_sec, "campaign.segment_sec")
    _duration_field(total_fuzz_sec, "campaign.total_fuzz_sec", allow_zero=True)
    hard_mount_age_sec = core.number(
        cobj["hard_mount_age_sec"], "campaign.hard_mount_age_sec",
        minimum=0.0)
    if hard_mount_age_sec > 0 and segment_seconds >= hard_mount_age_sec:
        raise core.ConfigError(
            "campaign.segment_sec must be below campaign.hard_mount_age_sec")
    stall_timeout_sec = core.number(
        cobj["stall_timeout_sec"], "campaign.stall_timeout_sec",
        minimum=0.0)
    fuzz_checkpoint_interval_sec = core.number(
        cobj["fuzz_checkpoint_interval_sec"],
        "campaign.fuzz_checkpoint_interval_sec", minimum=0.0)

    return HmdfsCampaignConfig(
        run_dir=run_dir,
        feedback_dir=feedback_dir,
        fuzzer_config=fuzzer_config,
        mounts=mounts,
        sources=sources,
        caches=caches,
        baselines=baselines,
        agent_logs=agent_logs,
        agent_bin=agent_bin,
        agent_pattern=agent_pattern,
        cids=cids,
        init_ip=init_ip,
        base_port=base_port,
        top_marker=top_marker,
        segment_sec=segment_sec,
        total_fuzz_sec=total_fuzz_sec,
        hard_mount_age_sec=hard_mount_age_sec,
        stall_timeout_sec=stall_timeout_sec,
        fuzz_checkpoint_interval_sec=fuzz_checkpoint_interval_sec,
    )


def parse_hmdfs_config_payload(payload: Any) -> HmdfsWatchdogConfig:
    common, extras = core.parse_common_config(
        payload, required_extra_fields=("campaign",))
    campaign = parse_campaign_config(extras["campaign"])
    return HmdfsWatchdogConfig(
        name=common.name,
        host_log_dir=common.host_log_dir,
        qemu=common.qemu,
        ssh=common.ssh,
        probe=common.probe,
        recovery=common.recovery,
        campaign=campaign,
    )


def load_hmdfs_config(path: str) -> HmdfsWatchdogConfig:
    return parse_hmdfs_config_payload(core.read_config_payload(path))


def _number_arg(value: Any) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return format(number, ".15g")


def hmdfs_recovery_script_args(config: HmdfsWatchdogConfig) -> List[str]:
    c = config.campaign
    return [
        c.run_dir,
        c.feedback_dir,
        c.fuzzer_config,
        c.top_marker,
        c.agent_bin,
        c.agent_pattern,
        ";".join(c.cids),
        c.init_ip,
        str(c.base_port),
        c.segment_sec,
        c.total_fuzz_sec,
        _number_arg(c.hard_mount_age_sec),
        _number_arg(c.stall_timeout_sec),
        _number_arg(c.fuzz_checkpoint_interval_sec),
        c.mounts[0],
        c.mounts[1],
        c.mounts[2],
        c.sources[0],
        c.sources[1],
        c.sources[2],
        c.caches[0],
        c.caches[1],
        c.caches[2],
        c.baselines[0],
        c.baselines[1],
        c.baselines[2],
        c.agent_logs[0],
        c.agent_logs[1],
        c.agent_logs[2],
    ]


def build_hmdfs_recovery_invocation(
    config: HmdfsWatchdogConfig,
    *,
    script_dir: Optional[str] = None,
) -> core.RecoveryInvocation:
    base_dir = script_dir if script_dir is not None else \
        os.path.dirname(os.path.abspath(__file__))
    return core.RecoveryInvocation(
        script_path=os.path.join(base_dir, "hmdfs_vm_guest_recover.sh"),
        args=tuple(hmdfs_recovery_script_args(config)),
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    return core.run_cli(
        argv,
        description="Host-side HMDFS VM crash watchdog",
        load_config_fn=load_hmdfs_config,
        recovery_builder=build_hmdfs_recovery_invocation,
    )


if __name__ == "__main__":
    raise SystemExit(main())
