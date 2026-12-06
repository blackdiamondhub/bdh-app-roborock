from django.urls import path

from . import views

urlpatterns = [
    path("", views.index, name="roborock_index"),
    path("state/", views.state, name="roborock_state"),
    path("control/", views.control, name="roborock_control"),
]
