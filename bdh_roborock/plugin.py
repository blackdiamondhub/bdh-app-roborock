from bdh_sdk import PluginSpec, SettingsPage, Tile
from bdh_sdk.plugins import LIFECYCLE_ON_DEMAND, NETWORK_LAN

spec = PluginSpec(
    id="roborock",
    app="bdh_roborock",
    urls="bdh_roborock.urls",
    tiles=(
        Tile("Roborock", "roborock_index", "roborock/hub/icon.svg", section="lodge",
             subtitle="Robot vacuum", order=60),
    ),
    status="bdh_roborock.homepage.status",
    shortcuts="bdh_roborock.homepage.shortcuts",
    run_shortcut="bdh_roborock.homepage.run_shortcut",
    # Assistant tools: start, pause, resume, send home and status, for guests
    # too. Starts need no tap (low-risk and stoppable); see voice.py.
    tools="bdh_roborock.voice.tools",
    run_tool="bdh_roborock.voice.run_tool",
    settings_pages=(
        SettingsPage("Roborock account", "roborock_settings", icon="fas fa-robot",
                     subtitle="Sign in and pick the robot"),
    ),
    api_version=2,
    # Commands go to the robot over the home network (local TCP 58867) only;
    # the cloud is used for sign-in, the map and room names.
    network=NETWORK_LAN,
    lifecycle=LIFECYCLE_ON_DEMAND,
    # Phase 0 peaked at 124 MB with the library's device manager; this app
    # connects one robot directly. Measured in the sandbox: see the README.
    memory_mb=192,
    # Only to tell the admin when a clean didn't finish (once per run; see history.py).
    permissions=("notify.phone",),
)
