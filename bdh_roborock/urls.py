from django.urls import path

from . import views

urlpatterns = [
    path("", views.index, name="roborock_index"),
    path("voice/<str:job>/", views.voice, name="roborock_voice"),
    path("api/state", views.state, name="roborock_state"),
    path("api/map", views.map_data, name="roborock_map"),
    path("api/command", views.command, name="roborock_command"),
    path("settings/", views.settings_page, name="roborock_settings"),
    path("settings/state", views.settings_state, name="roborock_settings_state"),
    path("settings/send", views.signin_send, name="roborock_signin_send"),
    path("settings/verify", views.signin_verify, name="roborock_signin_verify"),
    path("settings/choose", views.signin_choose, name="roborock_signin_choose"),
    path("settings/cancel", views.signin_cancel, name="roborock_signin_cancel"),
    path("settings/signout", views.signout, name="roborock_signout"),
]
