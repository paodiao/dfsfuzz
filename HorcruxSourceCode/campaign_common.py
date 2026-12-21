"""DFS-agnostic campaign helpers shared by the NFS runner.

The GlusterFS campaign is currently the stable reference implementation for
state, pending recovery, fuzzer invocation, summary parsing and guidance
handling.  While a long GlusterFS run is active, the NFS campaign imports
those helpers instead of moving/rewriting the live module.  This keeps the
NFS work additive and avoids changing the already-running GlusterFS path.

A later cleanup can move the implementation here and make
``run_glusterfs_campaign`` a thin wrapper without changing behaviour.
"""
from __future__ import annotations

import run_glusterfs_campaign as _base


CampaignError = _base.CampaignError
CampaignInterrupted = _base.CampaignInterrupted
DEFAULT_CAMPAIGN_STATE = _base.DEFAULT_CAMPAIGN_STATE
CAMPAIGN_STATE_FILENAME = _base.CAMPAIGN_STATE_FILENAME
RECOVERY_PENDING_FILENAME = _base.RECOVERY_PENDING_FILENAME

log = _base.log
_duration = _base._duration
_option_value = _base._option_value
_option_float = _base._option_float
_fuzzer_command = _base._fuzzer_command
_feedback_root = _base._feedback_root
_resume_ready = _base._resume_ready
_read_summary = _base._read_summary
_clear_summary = _base._clear_summary
_started_marker_path = _base._started_marker_path
_clear_started_marker = _base._clear_started_marker
_fuzzer_started = _base._fuzzer_started
_feedback_bug_count = _base._feedback_bug_count
_segment_bug_count = _base._segment_bug_count
_segment_elapsed = _base._segment_elapsed
_startup_allowed = _base._startup_allowed
_campaign_dir = _base._campaign_dir
_state_path = _base._state_path
_pending_path = _base._pending_path
_atomic_write_json = _base._atomic_write_json
_load_campaign_state = _base._load_campaign_state
_write_campaign_state = _base._write_campaign_state
_read_pending = _base._read_pending
_write_pending = _base._write_pending
_clear_pending = _base._clear_pending
_format_seconds = _base._format_seconds
_format_stamp = _base._format_stamp
_print_campaign_state = _base._print_campaign_state
_segment_progress = _base._segment_progress
_mount_failure_kind = _base._mount_failure_kind
_unexpected_stop_reason = _base._unexpected_stop_reason
_register_mount_failure = _base._register_mount_failure
_update_progress_baselines = _base._update_progress_baselines
_append_record = _base._append_record
_guidance_int = _base._guidance_int
_guidance_number = _base._guidance_number
_guidance_weights = _base._guidance_weights
_weights_regressed = _base._weights_regressed
_read_guidance = _base._read_guidance
_initial_run_state_exists = _base._initial_run_state_exists
_stop_fuzzer = _base._stop_fuzzer
_run_fuzzer_restore = _base._run_fuzzer_restore
_preserve_startup_evidence = _base._preserve_startup_evidence
_guidance_record = _base._guidance_record
_write_segment_record = _base._write_segment_record
_install_signal_handlers = _base._install_signal_handlers
_restore_signal_handlers = _base._restore_signal_handlers
_acquire_lock = _base._acquire_lock

URGENT_STOP_GRACE_SEC = _base.URGENT_STOP_GRACE_SEC
URGENT_TERM_GRACE_SEC = _base.URGENT_TERM_GRACE_SEC
URGENT_AGE_MARGIN_SEC = _base.URGENT_AGE_MARGIN_SEC
HEALTH_PROBE_RESERVE_SEC = _base.HEALTH_PROBE_RESERVE_SEC

__all__ = [name for name in globals() if not name.startswith("__")]
