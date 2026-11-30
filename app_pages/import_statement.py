from app import _load_page_context, _render_import_page, _show_pending_notices

_, repository, _, _ = _load_page_context()
_show_pending_notices()
_render_import_page(repository)
