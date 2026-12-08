from datetime import timedelta

from django.utils import timezone


def nav(request):
    if not getattr(request, "user", None) or not request.user.is_authenticated:
        return {}
    from .services import open_exceptions
    today = timezone.localdate()
    return {"open_count": len(open_exceptions(today - timedelta(days=35), today))}
