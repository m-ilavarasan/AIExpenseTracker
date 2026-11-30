from app import (
    _load_page_context,
    _render_local_data_page,
    _show_pending_notices,
)

settings, repository, _, _ = _load_page_context()
_show_pending_notices()
_render_local_data_page(settings, repository)
