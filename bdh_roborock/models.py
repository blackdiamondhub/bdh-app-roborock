"""The History tab's saved runs (#15). Ids, numbers and the run's own drawing only.

Every row belongs to one link: ``robot`` (the duid hash) plus ``link`` (a token
minted when a robot is chosen, kept across a sign-in to the same robot). A
sign-out, unlink or another robot deletes them all (see :mod:`runs`).
"""

from django.db import models


class Run(models.Model):
    MAP_NONE, MAP_KEPT, MAP_FAILED = "none", "kept", "failed"

    robot = models.CharField(max_length=32)
    link = models.CharField(max_length=32)
    begin = models.BigIntegerField()            # the robot's record id
    end = models.BigIntegerField(default=0)
    duration = models.IntegerField(default=0)
    area = models.BigIntegerField(default=0)    # mm²
    error = models.IntegerField(default=0)
    complete = models.IntegerField(default=0)
    finish = models.IntegerField(default=-1)
    start_type = models.IntegerField(default=-1)
    map_flag = models.IntegerField(default=-1)
    verdict = models.CharField(max_length=16)
    segs = models.JSONField(null=True)          # the run's segment ids (its map's block 11)
    stop = models.IntegerField(null=True)       # the segment it stopped in
    hid = models.BigIntegerField(null=True)     # the map version it was drawn on
    drawing = models.JSONField(null=True)       # masks.MapView.as_json() with the path, ≤ 96 KB
    map = models.CharField(max_length=8, default=MAP_NONE)
    map_tries = models.IntegerField(default=0)
    routine = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["robot", "link", "begin"], name="rr_run_once")]
        indexes = [models.Index(fields=["robot", "link", "-begin"], name="rr_run_recent")]


class Sent(models.Model):
    """A start the hub sent that the robot then began: who asked (voice or the hub page)."""

    VOICE, HUB = "voice", "hub"

    robot = models.CharField(max_length=32)
    link = models.CharField(max_length=32)
    via = models.CharField(max_length=8)
    ran_at = models.BigIntegerField()           # when the watcher saw that run start
