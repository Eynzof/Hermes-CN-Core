"""[CN-fork] PyInstaller hook for lark-oapi (飞书 / Lark SDK, bundled for the Feishu adapter).

lark-oapi 1.7.5 ships ``lark_oapi.api.gray_test_open_sg.v1.model/__init__.py`` importing a
``department_id`` module that is not in the wheel, so a plain ``--collect-submodules lark_oapi``
dies in PyInstaller's isolated child. That subpackage is a Lark gray-release test API the adapter
never imports; collect everything else.
"""

from PyInstaller.utils.hooks import collect_submodules, copy_metadata

_BROKEN = "lark_oapi.api.gray_test_open_sg"

hiddenimports = collect_submodules(
    "lark_oapi",
    filter=lambda name: name != _BROKEN and not name.startswith(_BROKEN + "."),
    on_error="warn once",
)
datas = copy_metadata("lark-oapi")
