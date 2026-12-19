#!/usr/bin/env python3
"""NFS reference backend and CLI entrypoint for the host VM watchdog.

Generic VM detection/restart/SSH/recovery state-machine code lives in
``vm_watchdog_core.py``.  This module supplies only the NFS-specific pieces:

* the ``campaign`` configuration schema and validation;
* the 21 positional arguments consumed by ``nfs_vm_guest_recover.sh``;
* the recovery-script path and the CLI entrypoint.

See ``docs/horcrux-vm-watchdog.md`` for the full NFS runbook and the guide
for implementing other DFS watchdogs on top of ``vm_watchdog_core.py``.
"""
from __future__ import annotations

import argparse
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
    "server_ips",
    "hostnames",
    "export_top",
    "baseline",
    "top_marker",
    "mount_opts",
    "segment_sec",
    "total_fuzz_sec",
    "hard_mount_age_sec",
    "stall_timeout_sec",
    "fuzz_checkpoint_interval_sec",
)


@dataclass(frozen=True)
class NfsCampaignConfig:
    run_dir: str
    feedback_dir: str
    fuzzer_config: str
    mounts: Tuple[str, str, str]
    server_ips: Tuple[str, str, str]
    hostnames: Tuple[str, str, str]
    export_top: str
    baseline: str
    top_marker: str
    mount_opts: str
    segment_sec: str
    total_fuzz_sec: str
    hard_mount_age_sec: float
    stall_timeout_sec: float
    fuzz_checkpoint_interval_sec: float


@dataclass(frozen=True)
class NfsWatchdogConfig(core.VmWatchdogConfig):
    campaign: NfsCampaignConfig


def _three_distinct_paths(value: Any, field: str) -> Tuple[str, str, str]:
    if not isinstance(value, list) or len(value) != 3:
        raise core.ConfigError("%s must be an array of exactly 3 paths" % field)
    items = tuple(core.abs_path(item, "%s[%d]" % (field, index))
                  for index, item in enumerate(value))
    if len(set(items)) != 3:
        raise core.ConfigError("%s values must be distinct" % field)
    return items  # type: ignore[return-value]


def _parse_duration_seconds(text: str, field: str) -> int:
    try:
        from config import parse_duration
    except ImportError as exc:
        raise core.ConfigError(
            "%s: cannot import config.parse_duration; keep "
            "HorcruxSourceCode/config.py alongside nfs_vm_watchdog.py: %s" %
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


def parse_campaign_config(value: Any) -> NfsCampaignConfig:
    cobj = core.require_object(value, "campaign")
    core.require_exact_fields(cobj, CAMPAIGN_FIELDS, CAMPAIGN_FIELDS, "campaign")
    mounts = _three_distinct_paths(cobj["mounts"], "campaign.mounts")
    server_ips = core.three_distinct_strings(cobj["server_ips"],
                                              "campaign.server_ips")
    hostnames = core.three_distinct_strings(cobj["hostnames"],
                                             "campaign.hostnames")
    export_top = core.abs_path(cobj["export_top"], "campaign.export_top")
    baseline = core.abs_path(cobj["baseline"], "campaign.baseline")
    if posixpath.normpath(export_top) == "/" or \
            posixpath.normpath(baseline) == "/":
        raise core.ConfigError("campaign.export_top/baseline must not be /")
    if core.path_within(export_top, baseline) or \
            core.path_within(baseline, export_top):
        raise core.ConfigError(
            "campaign.export_top and campaign.baseline must not contain each other")
    top_marker = core.plain_string(cobj["top_marker"], "campaign.top_marker")
    if "/" in top_marker or top_marker in (".", ".."):
        raise core.ConfigError("campaign.top_marker must be a single path component")
    if posixpath.basename(export_top) != top_marker:
        raise core.ConfigError(
            "campaign.top_marker must equal the basename of campaign.export_top "
            "(export_top must be a direct child of the export root)")
    mount_opts = core.plain_string(cobj["mount_opts"], "campaign.mount_opts")
    if mount_opts.startswith("-"):
        raise core.ConfigError("campaign.mount_opts must not start with '-'")
    segment_sec = core.plain_string(cobj["segment_sec"], "campaign.segment_sec")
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
    return NfsCampaignConfig(
        run_dir=core.abs_path(cobj["run_dir"], "campaign.run_dir"),
        feedback_dir=core.abs_path(cobj["feedback_dir"],
                                   "campaign.feedback_dir"),
        fuzzer_config=core.abs_path(cobj["fuzzer_config"],
                                    "campaign.fuzzer_config"),
        mounts=mounts,
        server_ips=server_ips,
        hostnames=hostnames,
        export_top=export_top,
        baseline=baseline,
        top_marker=top_marker,
        mount_opts=mount_opts,
        segment_sec=segment_sec,
        total_fuzz_sec=total_fuzz_sec,
        hard_mount_age_sec=hard_mount_age_sec,
        stall_timeout_sec=stall_timeout_sec,
        fuzz_checkpoint_interval_sec=fuzz_checkpoint_interval_sec,
    )


def parse_nfs_config_payload(payload: Any) -> NfsWatchdogConfig:
    common, extras = core.parse_common_config(
        payload, required_extra_fields=("campaign",))
    campaign = parse_campaign_config(extras["campaign"])
    return NfsWatchdogConfig(
        name=common.name,
        host_log_dir=common.host_log_dir,
        qemu=common.qemu,
        ssh=common.ssh,
        probe=common.probe,
        recovery=common.recovery,
        campaign=campaign,
    )


def load_nfs_config(path: str) -> NfsWatchdogConfig:
    return parse_nfs_config_payload(core.read_config_payload(path))


def _number_arg(value: Any) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return format(number, ".15g")


def nfs_recovery_script_args(config: NfsWatchdogConfig) -> List[str]:
    c = config.campaign
    return [
        c.run_dir,
        c.feedback_dir,
        c.fuzzer_config,
        c.export_top,
        c.baseline,
        c.top_marker,
        c.mount_opts,
        c.segment_sec,
        c.total_fuzz_sec,
        _number_arg(c.hard_mount_age_sec),
        _number_arg(c.stall_timeout_sec),
        _number_arg(c.fuzz_checkpoint_interval_sec),
        c.mounts[0],
        c.mounts[1],
        c.mounts[2],
        c.server_ips[0],
        c.server_ips[1],
        c.server_ips[2],
        c.hostnames[0],
        c.hostnames[1],
        c.hostnames[2],
    ]


def build_nfs_recovery_invocation(
    config: NfsWatchdogConfig,
    *,
    script_dir: Optional[str] = None,
) -> core.RecoveryInvocation:
    base_dir = script_dir if script_dir is not None else \
        os.path.dirname(os.path.abspath(__file__))
    return core.RecoveryInvocation(
        script_path=os.path.join(base_dir, "nfs_vm_guest_recover.sh"),
        args=tuple(nfs_recovery_script_args(config)),
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    return core.run_cli(
        argv,
        description="Host-side NFS VM crash watchdog",
        load_config_fn=load_nfs_config,
        recovery_builder=build_nfs_recovery_invocation,
    )


if __name__ == "__main__":
    raise SystemExit(main())
