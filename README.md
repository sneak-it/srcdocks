# SRCDockS

Easy to use system that allows deduplicated hosting / management of Source Engine based game servers. Unlike other solutions, this one completely throws the idea of Docker and how a container should be static / unchangeable out of the window as you otherwise cannot really host gameservers in a good fashion.

This system consists of one Management (Watchdog) image and the server image itself.

## Watchdog (srcdocks:latest / srcdocks:watchdog)

The watchdogs purpose is to keep the local "repository" of the desired servers, as well as Meta- and SourceMod up to date.

#### Mounts:

1. `/repo` - The main directory where all servers will be downloaded / saved into to be made available for servers.

#### Env variables:

1. `SM_VERSION` - Major SourceMod version to maintain, currently defaults to 1.12 (Stable)
2. `MM_VERSION` - Major MetaMod version to maintain, currently defaults to 1.12 (Stable)
3. `KEEPCOUNT` - The amount of versions to store per server type
4. `APPS` - Which *server types* should be maintained
5. `STEAMCMD_LOGIN` - Login details passed to SteamCMD. Format is `accountname [password] [MFA Code]`
6. `CSGO_APPID_PATCH` - When unset or 1, rewrites `csgo/steam.inf` to the CS:GO legacy AppID (4465480) on every 740 download. Set to 0 to leave the file as Valve ships it.
7. `CHECK_INTERVAL` - Seconds between Steam update checks, defaults to 300 seconds (5 minutes). The endpoint is rate limited per IP and answers with an HTML error page when it throttles you, so raise this if you see failed checks in the log.

**APPS** should be a comma-seperated list of which server types (CS2, CS:S, TF2, ...) you want to run using the Server image. These are passed in the format of `server_folder_name:download_appid:version_appid`, so for CS2 it is currently `cs2cl:730`. `cs2cl` in this case is important because based off that various hacks are applied to run the client binaries properly because Valve decided to not give us server binaries on release. If `download_appid` and `version_appid` match you can omit `version_appid`.

### CS:GO Specifics

For CS:GO set `APPS` to `csgo:740`. Neither 740 nor the CS:GO legacy AppID (4465480) currently serves a version feed, so after the initial download the watchdog leaves the files alone until one of them starts reporting a version again. Use `VERSION_PIN` on the server if you want to stay on a specific build should that happen.

The watchdog rewrites `csgo/steam.inf` to `appID=4465480` for every 740 (CS:GO) download, so servers advertise the legacy AppID that clients actually run. Set `CSGO_APPID_PATCH=0` to skip this and keep the shipped `appID=730`, for example if your clients still use `csgo_legacy` branch of CS2 instead. Consequences of leaving it on:

1. Your GSLT must be created with base app **4465480**. A 730 token fails validation against a patched server.
2. Players cannot join without the **NoLobbyReservation** plugin, as the official lobby reservation path is gone.
3. While the community server browser does not list these servers, the Steam server browser does. Using `connect <ip>` in the game console works as well.

**KEEPCOUNT** is used to keep a history of server files per server type. This should NOT be lower than 2. The versions themselves are de-duplicated themselves as well using Hardlinks, so only whatever changes between versions is used up as extra space.

## Server (srcdocks:server)

The server image makes use of the supplied server binaries of the watchdog. Its entrypoint makes sure to link to the latest version available on restart and uses the `-autoupdate` cmdline argument of SRCDS to automatically shut down (And thus switch to a possibly available update) whenever it is outdated.

The entire server structure is rebuilt on every restart, so any files actively written while the server is running will be deleted in this process. If your server is writing files which you need to keep (e.g. SourceMod logs) make sure to use [Overlays](#overlays-overlays) (e.g. `/srcds/srv/cstrike/addons/sourcemod/logs`)

#### Mounts:

1. `/repo` - The directory maintained by the Watchdog container. Can / Should be mounted as read-only
2. `/custom` - Custom files specific to this server
3. `/layers` - Custom layers unspecific to this server (Plugins that are reused, configs, ...)
4. `/overlays` - The function of overlays and how it differs from customs and layers is explained in detail below

#### Env variables:

1. `APP_NAME` - The name of the server type (e.g. `csgo`)
2. `SRCDS_ARGS` - cmdline arguments to pass to the server (e.g. `-tickrate 128 -nobots`)
3. `NO_BSP_CVAR` - If true (1) will delete the `bspconvar_whitelist.txt` file upon start which prevents maps from changing server cvars and removes a lot of verbose console spam.
4. `SRCDS_RUN` - If true (1) will use the `srcds_run` script instead of directly running the `srcds_linux` binary. I'm unsure if my implementation is going to break with some mod so I've added `srcds_run` as a fallback for now. Might be removed in the future. **This is forced on for cs2cl servers**
5. `IP` - IP to bind the server to, defaults to 0.0.0.0
6. `PORT` - Port to bind the server to, defaults to 27015
7. `STOCK_SM_PLUGINS` (Irrelevant to CS2) - If not empty (Default) will delete all but the specified default plugins that ship with SourceMod. If you want to keep Basebans and Basecommands you would specify `basebans,basecommands`. If you want to delete all plugins just specify any non-empty value thats not the name of a default plugin.
8. `VERSION_PIN` - Can be used to pin the Server to a specific version rather than using the latest version (Full folder name, ex v_13337)
9. `FAKELATEST` - When set / not empty, the server will use the `steam.inf` file from the latest version, no matter what version the server files are actually from. Game Updates often are non-breaking to the network protocol but can be breaking to plugins, this can be used as a stopgap in case of breaking updates to get the server back up until patches are available for the parts that broke.
10. `AUTOUPDATE` - When unset or 1, defaults to server auto updating. When set to 0, server will NOT automatically update.
11. `SRCDS_BIN` - Name of the server binary to run, defaults to `srcds_linux`. Set this to `srcds_linux64` for games that only ship a 64bit binary. Ignored when `SRCDS_RUN=1`, as `srcds_run` picks the binary itself.
12. `OVERLAY_MODE` - `replace` (default) or `merge`. Controls whether an overlay replaces the folder it is mounted over or adds to it. See [Overlays](#overlays-overlays).

IP / PORT are also what will be accessed to do the healthcheck. If you need to access a different IP/port for that you can override it with `HEALTH_IP` and `HEALTH_PORT` respectively. A wildcard `IP` (`0.0.0.0` / `::`) is a bind address rather than a destination, so in that case the healthcheck queries the containers own hostname instead, as SRCDS does not answer queries arriving on loopback.

**⚠ The server needs a pty. Set `stdin_open: true` and `tty: true` (`docker run -it`), otherwise SRCDS never executes its startup commands, meaning your `+map` never runs, the server sits hibernating without a level loaded, answers no queries and eventually segfaults.**

**ℹ Depending on how your network is set up, you might want to / have to use host networking instead of a bridge, for example when you're using a failover IP, as otherwise you're unable to bind to your failover IP, and with GSLT / the game coordinator that would mean players need to access your server trough your primary ip, not your failover IP**

### Layers (/layers/*)

Layers allow you to have various seperate additions to add to a server, like one folder to add a certain sourcemod plugin and whatever files it needs, another one to adds configs and so on. The advantage of a setup like this is that you can easily reuse things that you use on multiple servers without the need to explicitly copy them into the...

### Custom directory (/custom/*)

Like layers, everything in the custom directory is linked into the server on launch, but unlike layers files that are in this directory are meant to be ones that are specific to this server, like configurations that differ from one server to another, etc. Additionally, Custom files have priority over layers. So if a layer creates a certain file which also exists in the custom directory it will be overwritten.

**⚠️ Both the Custom directory and Layers take all the *files* and link them in the respective places at startup of the server, and while you can modify existing custom files while the server is running (And the changes are instantly applied since the files are symlinked) to add new files you need to restart the server and thus cause a rebuild**

### Overlays (/overlays/*)

Overlays are basically a combination and more powerful alternative to the two prior features. Overlays are used to link entire folders into the server. One example for this would be if you want to have a shared folder of maps thats used across all servers. This would of course work using a layer since it would link all the maps into the server on start, but if you add a map afterwards it would not be available to the server, and if the server was to download a map at runtime, it would not make it to the host folder.

Another example would be having recorded demos actually save to the host folder instead of vanishing on server restart.


**⚠️ All of these are applied to the *base mod folder*, not the base server folder. So for CS:GO the files land in `/srcds/srv/csgo`**

##### Example for a Layer:

You have a folder on your host with the structure `<layer folder>/addons/sourcemod/extensions/*`, `*` in that case being the extensions you want to be part of this layer. You would then mount `<layer folder>` into the server at `/layers/<any name>`.

##### Custom folder:

The structure of custom folders and layers is exactly the same, except that files that have been added by a layer can be overwritten by ones that possibly exist in a custom folder

##### Overlays:

Overlays function very similarly to the Custom folder and Layers, except the startup script of the server looks for any mountpoints in the Overlays folder and links those folders in place of what might already be there. So for an example, you could have a folder on your host called `workshopmaps` which you then mount to the server container at the path `/overlays/maps/workshop`. the host workshop maps folder is then linked in place of the `<mod>/maps/workshop` folder

With `OVERLAY_MODE=merge` the folder is seeded with whatever the game shipped there before the swap, so the overlay *adds to* that folder rather than replacing it. See [Merge mode](#merge-mode-overlay_modemerge).

#### Merge mode (`OVERLAY_MODE=merge`)

By default an overlay **replaces** the folder it is mounted over: the shipped contents are deleted and
the folder is linked to your host folder. That is what you want for demos or SourceMod logs, and what
you do *not* want for maps, since Source requires every map to sit directly in `<mod>/maps` and you
would lose the stock ones.

`OVERLAY_MODE=merge` seeds your host folder with the shipped contents first, as symlinks into `/repo`.
`<mod>/maps` then *is* your host folder, holding both stock and custom maps. Adding a map while the
server runs makes it immediately available, with no restart, and anything the server downloads at
runtime is kept. The stock maps cost about 110 bytes each as links; **no map data is duplicated**.

The shared-maps setup this is for is one folder **per game**, mounted on every server of that game:

```yaml
csgo-1:
  environment: { APP_NAME: csgo, OVERLAY_MODE: merge }
  volumes: [ "./shared/csgo-maps:/overlays/maps" ]
csgo-2:
  environment: { APP_NAME: csgo, OVERLAY_MODE: merge }
  volumes: [ "./shared/csgo-maps:/overlays/maps" ]   # same game, same folder
tf2-1:
  environment: { APP_NAME: tf2, OVERLAY_MODE: merge }
  volumes: [ "./shared/tf2-maps:/overlays/maps" ]    # its own folder
```

Do not point servers of *different* games at one folder. Each would seed its own stock files in and
they would fight on every restart.

**⚠️ Merge writes into your host folder**, which is the trade it makes. Consequences worth knowing:

1. The folder must be writable by the container user (build arg `UID`, default 1000). Note that Docker
   creates a missing bind-mount source owned by **root**, so a brand new folder usually is not. A
   non-writable overlay is skipped with a warning rather than applied, so the server still boots with
   its stock files instead of crash-looping with none.
2. The folder gains symlinks pointing at `/repo/...` *container* paths. They look broken from the host
   and will show up in any backup or `rsync` of that folder.
3. Stale links are cleaned on every server start, so the folder is only self-maintaining for as long
   as a server still mounts it. Detach it and the leftovers are yours to clean.
4. Subfolders the game ships (`maps/graphs`, `maps/workshop`) appear as real directories in your folder.
5. Servers sharing a folder while on **different `VERSION_PIN` builds** will fight over the stock
   links, each re-pointing them at its own version on boot. Do not share a folder across pinned
   versions. The same applies to a server with `AUTOUPDATE=0`, which never reboots and so never
   reseeds.
6. Servers sharing a folder must mount the same `/layers`, and must not use `/custom` for a path they
   merge. Layer and custom files reach the folder as links too, and each server start deletes the ones
   it does not have mounted, so a map that got there through one server's `/custom` is removed from
   under the others while they run. Anything meant for every server belongs in the shared folder
   itself, which is the point of it.
7. Do not merge an overlay over anything under `addons/`. `STOCK_SM_PLUGINS` and the Metamod /
   SourceMod links are applied before overlays, so merging there both defeats them and deposits stock
   addon links in your folder.
8. Several servers of one game restarting together (which is what a game update causes) briefly race
   on the same folder. It is self-correcting and sub-second, so there is no locking.

### Extras

#### Healthcheck

The server image includes a docker healthcheck which sends [A2S_INFO](https://developer.valvesoftware.com/wiki/Server_queries#A2S_INFO) server queries to the server and checks if a valid response is received

#### Back-off restart

If the server crashes within 60 seconds of starting up it will keep increasing the delay between restarts up to 32 seconds to mitigate log-spam incase an update breaks something causing a bootloop. The restart delay will be reset to 1 second again once the server was able to be up for more than 60 seconds.
