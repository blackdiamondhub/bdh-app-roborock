from django.urls import path

from . import views

urlpatterns = [
    path("", views.index, name="roborock_index"),
    path("api/state", views.state, name="roborock_state"),
    path("api/map", views.map_data, name="roborock_map"),
    path("api/command", views.command, name="roborock_command"),
    path("api/seen", views.seen, name="roborock_seen"),
    path("api/rotation", views.save_rotation, name="roborock_rotation"),
    path("api/history/data", views.history_data, name="roborock_history_data"),
    path("api/history/refresh", views.history_refresh, name="roborock_history_refresh"),
    path("api/history/map", views.history_map, name="roborock_history_map"),
    path("settings/", views.settings_page, name="roborock_settings"),
    path("settings/state", views.settings_state, name="roborock_settings_state"),
    path("settings/send", views.signin_send, name="roborock_signin_send"),
    path("settings/verify", views.signin_verify, name="roborock_signin_verify"),
    path("settings/choose", views.signin_choose, name="roborock_signin_choose"),
    path("settings/cancel", views.signin_cancel, name="roborock_signin_cancel"),
    path("settings/signout", views.signout, name="roborock_signout"),
    path("settings/ready", views.ready_save, name="roborock_ready"),
]
