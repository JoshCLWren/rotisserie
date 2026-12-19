"use strict";
/* Thin entry for the control-room script. web.py and
   factory/scripts/build_hosted_control_room.py collect these modules, in
   this order, into the single /web_ui.js asset. Add a new view as a module
   file under src/rotisserie/web_ui/ and list it here. */
const WEB_UI_MODULES = [
  "web_ui/core.js",
  "web_ui/store.js",
  "web_ui/actions.js",
  "web_ui/workers.js",
  "web_ui/overview.js",
  "web_ui/queue.js",
  "web_ui/models.js",
  "web_ui/settings.js",
  "web_ui/outcomes.js",
  "web_ui/workbench.js",
  "web_ui/item_tracker.js",
  "web_ui/switches.js",
  "web_ui/jobs.js",
  "web_ui/unstick.js",
  "web_ui/launcher.js",
  "web_ui/bindings.js",
  "web_ui/diagnostics.js",
  "web_ui/boot.js"
];
