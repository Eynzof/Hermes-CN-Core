"""Default ``browser.workflow`` config block (pure-data leaf for config_defaults.py).

All features gate on ``mode: visual``. Default ``classic`` keeps schema description,
parameters and return JSON byte-identical to pre-workflow ``browser_exec``.
"""

BROWSER_WORKFLOW_DEFAULTS = {
    "mode": "classic",  # classic | visual (visual is opt-in until repaired evals pass)
    "viewport": {"width": 1280, "height": 720},  # only mode=visual; width/height 0 disables pinning
    "device_scale_factor": 1,  # only mode=visual
    "image_edge": 1024,  # model image longest edge (0 = original size); encoded once on host
    "frame_seconds": 180,  # max age of a reusable main frame for zero-action batches
    "attach_unchanged_image": False,  # False omits duplicate pixels when screenshot_unchanged
    "history_images": 3,  # target frame count at eviction/compaction boundaries (eviction_aligned)
    "history_window_mode": "eviction_aligned",  # eviction_aligned (default, cache-safe) | rolling_window
    "batch_timeout_s": 120,  # internal batch deadline inside browser_exec's outer timeout_s
    "max_requests": 0,  # admitted non-final_result visual calls budget; 0 disables
    "require_final_result": False,  # hint-only; never changes classic behavior
    "upload_allowed_roots": [],  # extra allowed roots for upload_ledger (requires mode: visual)
    "max_upload_mb": 100,  # per-file size cap for page.upload when upload_ledger is on
    "upload_ledger": False,  # host allowlist + work_id upload ledger (requires mode: visual)
    "connection_guard": False,  # connection-only admission latch (requires mode: visual)
    "guard": {
        "forbidden_labels": [],  # trimmed button labels blocked on click/submit (requires mode: visual)
        "preserve_prefilled": False,  # protect initially non-empty non-password fields
    },
}
