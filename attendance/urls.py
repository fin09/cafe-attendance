from django.contrib.auth import views as auth
from django.urls import path

from . import views as v

urlpatterns = [
    path("login/", auth.LoginView.as_view(template_name="attendance/login.html", redirect_authenticated_user=True), name="login"),
    path("logout/", auth.LogoutView.as_view(), name="logout"),
    path("", v.live, name="live"),
    path("schedule/", v.schedule, name="schedule"),
    path("schedule/publish/", v.publish_week, name="publish_week"),
    path("schedule/copy/", v.copy_week, name="copy_week"),
    path("shift/add/", v.shift_edit, name="shift_add"),
    path("shift/<int:pk>/", v.shift_edit, name="shift_edit"),
    path("shift/<int:pk>/delete/", v.shift_delete, name="shift_delete"),
    path("employees/", v.employees, name="employees"),
    path("employees/add/", v.employee_add, name="employee_add"),
    path("employees/link/", v.link_device, name="link_device"),
    path("employees/<int:pk>/", v.card, name="card"),
    path("punches/", v.punches, name="punches"),
    path("punches/import/", v.import_upload, name="import"),
    path("punches/import/confirm/", v.import_confirm, name="import_confirm"),
    path("review/", v.review, name="review"),
    path("review/<int:pk>/decide/", v.decide, name="decide"),
    path("review/undo/<int:pk>/", v.undo, name="undo"),
    path("reports/", v.report, name="report"),
    path("reports/xlsx/", v.export_xlsx, name="export_xlsx"),
    path("reports/csv/", v.export_csv, name="export_csv"),
    path("reports/lock/", v.lock_view, name="lock"),
    path("reports/reopen/", v.reopen_view, name="reopen"),
    path("settings/", v.settings_view, name="settings"),
]
