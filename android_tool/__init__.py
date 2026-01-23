"""
android_tool - DEPRECATED

This module has been migrated to phone_touch/.
Only memory_analyze/ is still here and will be migrated in a future release.

For new code, please use:
  from phone_touch.android.* import ...
  from phone_touch.extensions.* import ...
  from phone_touch.core.* import ...
"""

import warnings

warnings.warn(
    "android_tool is deprecated. Use phone_touch.* instead.",
    DeprecationWarning,
    stacklevel=2,
)
