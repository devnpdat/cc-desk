"""Báo cáo điểm."""
from helpers import avg


def average_score(rows):
    """Điểm trung bình của rows (list dict có khoá 'score'). Rỗng -> 0.0."""
    return avg([r["score"] for r in rows])


def top_scores(rows, n):
    """n dòng có điểm cao nhất, điểm cao đứng trước."""
    return sorted(rows, key=lambda r: r["score"], reverse=True)[:n]
