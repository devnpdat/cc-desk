"""Phân trang danh sách."""


def total_pages(n_items, per_page):
    return -(-n_items // per_page)


def paginate(items, page, per_page):
    if per_page <= 0 or page < 1:
        raise ValueError("page >= 1 và per_page > 0")
    pages = total_pages(len(items), per_page)
    if page > pages:
        return {"items": [], "page": page, "total_pages": pages}
    start = (page - 1) * per_page
    return {"items": items[start:start + per_page], "page": page, "total_pages": pages}
