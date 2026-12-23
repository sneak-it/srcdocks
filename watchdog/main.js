//const Docker = require('dockerode');
//const docker = new Docker({socketPath: '/var/run/docker.sock'});

const fs = require("fs");
const {spawn, execSync, execFile} = require("child_process");
const execFileP = (require("util")).promisify(execFile);

const repoDir = "/repo";
const updateCheckUrl = "https://api.steampowered.com/ISteamApps/UpToDateCheck/v0001?version=1&format=json&appid=";
// The update check endpoint is rate limited per IP, so raising this reduces failed checks
const checkInterval = (Math.max(0, parseInt(process.env.CHECK_INTERVAL)) || 300) * 1000;
const keepCount = Math.max(0, parseInt(process.env.KEEPCOUNT)) || 3;

// Docker Graceful shutdown
process.on("SIGTERM", () => {
  process.exit(0);
});

const cleanupScripts = require("./cleanupScripts");
const {isAddonTarball} = require("./addonFilename");
const {getText, getJson} = require("./httpGet");

function getPatchVersionFromIni(iniContent) {
	const match = /PatchVersion=([0-9.]+)/.exec(iniContent)

	if(match && match[1])
		return match[1].replace(/[^0-9]/g, "");
}

function getInstalledVersion(path) {
	try {
		return getPatchVersionFromIni(fs.readFileSync(path))
	} catch(ex) {
		if(ex.code !== "ENOENT")
			throw ex;
	}

	return 0;
}

// latest/ counts as installed only once published, so an unpublished one is downloaded and published again
function getPublishedVersion(name) {
	const version = getInstalledVersion(AppManager.getSteamInfPath(name));

	return version && fs.existsSync(`${repoDir}/${name}/v_${version}`) ? version : 0;
}

// A server cannot start without at least one file of each group
const requiredFiles = (name) => name === "cs2cl"
	? [["game/bin/linuxsteamrt64/cs2"], ["steamclient.so"]]
	: [["srcds_linux", "srcds_linux64"]];

const missingFiles = (name, dir) => requiredFiles(name)
	.filter(group => !group.some(file => fs.existsSync(`${dir}/${file}`)))
	.map(group => group.join(" or "));

class AppManager {
	/**
	 *Creates an instance of AppManager.
	 * @param {{name: string, downloadId: string, versionId: string}} app
	 * @memberof AppManager
	 */
	constructor(app) {
		this.app = app;
		this.checkInstalledVersion();
	}

	static getSteamInfPath(appName) {
		if(appName === "cs2cl")
			return `${repoDir}/${appName}/latest/game/csgo/steam.inf`;

		return `${repoDir}/${appName}/latest/${appName}/steam.inf`;
	}

	getSteamInfPath() {
		return AppManager.getSteamInfPath(this.app.name);
	}

	checkInstalledVersion() {
		this.latestVersion = getPublishedVersion(this.app.name);
	}

	async updateCheck() {
		console.log("Checking %s (appid %s) for updates...", this.app.name, this.app.versionId);

		try {
			const latestVersion = await this.getLatestVersion();

			if(latestVersion > this.latestVersion) {
				console.log("Update detected for Appid %s(%s): %s => %s", this.app.downloadId, this.app.name, this.latestVersion, latestVersion);

				if(downloadManager.enqueueUpdate(this, latestVersion))
					this.latestVersion = latestVersion;
			} else if(latestVersion !== this.reportedVersion) {
				console.log("%s is up to date at version %s", this.app.name, latestVersion);
			}

			this.reportedVersion = latestVersion;
		} catch(ex) {
			console.error("Failed to check for update of %s:", this.app.name, ex);
			//throw ex;
		}
	}

	getLatestVersion() {
		return getJson(`${updateCheckUrl}${this.app.versionId}`)
			// Frozen apps (eg. legacy csgo) have no version feed; 1 still triggers the initial download.
			.then(json => json.response?.required_version || 1);
	}
}

/** @type {AppManager[]} */
const apps =
	(process.env.APPS || "csgo:740")
		.split(",")
		.filter(section => section.trim())
		.map(section => {
			const [name, downloadId, versionId] = section.split(":");
			const app = {name, downloadId, versionId: versionId || downloadId};

			if(!name || !/^\d+$/.test(app.downloadId) || !/^\d+$/.test(app.versionId)) {
				console.error("Invalid APPS entry %j, expected server_folder_name:download_appid[:version_appid]", section);
				process.exit(1);
			}

			return new AppManager(app);
		});

// Two entries with one name would publish into the same folder
for(const [i, {app}] of apps.entries()) {
	if(apps.findIndex(other => other.app.name === app.name) !== i) {
		console.error("APPS lists %s more than once", app.name);
		process.exit(1);
	}
}

let lastGameUpdate = Date.now();

//const basedir = `${repoDir}/${appStuff.name}`;

const downloadManager = new (class {
	constructor() {
		/** @type {{manager: AppManager, version: string}[]} */
		this.tasks = [];
	}

	/**
	 *
	 *
	 * @param {AppManager} manager
	 * @param {*} version
	 * @returns
	 */
	enqueueUpdate(manager, version) {
		/*
			We're already downloading this. If an update is pushed while we're in the process of downloading
			this app this would end up returning false and thus not enqueue the update - but it will repeadetly
			try again and eventually check if the then downloaded version is already the latest one
		*/
		if(this.tasks.some(x => /*x.version == version ||*/ x.manager === manager))
			return false;

		const installedVersion = getPublishedVersion(manager.app.name);

		if(installedVersion >= version) {
			console.warn("We were supposed to update app %s to version %s but we already have %s installed, ignoring...", manager.app.name, version, installedVersion);
			return true;
		}

		console.log("Enqueued download of AppID %s", manager.app.downloadId);

		this.tasks.push({manager, version});

		// If we just added the first task in a queue there isnt anyone left that would "resume" work
		if(this.tasks.length === 1)
			this.work();

		return true;
	}

	async work() {
		if(!this.tasks.length)
			return;

		const task = this.tasks[0];
		const {manager, version} = task;

		try {
			await this.downloadApp(`${repoDir}/${manager.app.name}`, manager.app);

			this.tasks.shift();

			manager.checkInstalledVersion();

			// The app can never reach the advertised version, so stop re-downloading it every check.
			if(manager.latestVersion < version) {
				console.warn("App %s is still version %s after installing %s, not retrying. Check the version_appid in APPS.", manager.app.name, manager.latestVersion, version);
				manager.latestVersion = version;
			}
		} catch(ex) {
			task.failures = (task.failures || 0) + 1;

			console.error("Failed to update / download %s, retrying later...", manager.app.name, ex);
			// We'll retry this later
			this.tasks.push(this.tasks.shift());
		}

		// Back off per task, otherwise a download that always fails respawns steamcmd every second
		if(this.tasks.length)
			setTimeout(() => this.work(), Math.min(1000 * 2 ** (this.tasks[0].failures || 0), 300000));
	}

	async downloadApp(appBaseDir, {downloadId, name}) {
		//Make sure theres actually something to download
		console.log("Downloading app %s...", name);

		// Prepare downloading directory

		//if(fs.existsSync(curVersionDir))
		//	execSync(`rm -rf ${curVersionDir}`);

		//IF there is a previous version, now is the time to link it, otherwise create the new dir
		//execSync(`cp -rl $(ls -td -- v_*/ | head -n 1) ${curVersionDir} || mkdir ${curVersionDir}`);

		/*
		Start updating the downloading folder, steamcmd will follow the symlinks and if it needs to
		update one of the files delete it (In which case it deletes the symlink) then download
		said file in place of the symlink
		*/
		await new Promise((res, rej) => {
			// Detached into its own process group, so a stall can kill the binary the wrapper script started
			const proc = spawn("/steamcmd/steamcmd.sh", [
				"+@ShutdownOnFailedCommand", "1",
				"+@NoPromptForPassword", "1",
				"+@bMetricsEnabled", "0",
				//"+@nCSClientRateLimitKbps", "0",
				"+force_install_dir", `${appBaseDir}/latest`,
				"+login", ...(process.env.STEAMCMD_LOGIN || "anonymous").split(" "),
				"+app_update", downloadId, "validate",
				"+quit"
			], {detached: true});

			let finished = false;
			let lastLogOutput = Date.now();
			const stallCheckInterval = 60000 * 3;

			const stallCheck = setInterval(() => {
				if(Date.now() - lastLogOutput < stallCheckInterval)
					return;

				rej(new Error(`SteamCMD produced no output for ${stallCheckInterval / 1000}s, killing it`));

				try {
					process.kill(-proc.pid, "SIGKILL");
				} catch {
					// The group is already gone
				}
			}, stallCheckInterval);

			proc.stdout.setEncoding("utf-8");
			proc.stdout.on("data", (data) => {
				//for(let x of data.toString("utf8").split("\n"))
					console.info(`[SteamCMD - ${downloadId}] ${data}`);

				if(data.includes(`Success! App '${downloadId}' fully installed.`))
					finished = true;

				lastLogOutput = Date.now();
			});

			proc.stderr.setEncoding("utf-8");
			proc.stderr.on("data", (data) => {
				console.error(`[SteamCMD - ${downloadId}] ${data}`);
				lastLogOutput = Date.now();
			});

			// Without this a spawn failure is an unhandled 'error' event, which kills the watchdog
			proc.on("error", (err) => {
				clearInterval(stallCheck);
				rej(err);
			});

			proc.on("exit", (code, signal) => {
				clearInterval(stallCheck);
				if(!finished || code !== 0)
					return rej(new Error(`SteamCMD exited (code ${code}, signal ${signal})${finished ? "" : " without reporting success"}`));

				res();
			});
		});

		this.publish(appBaseDir, {downloadId, name});
	}

	// Servers select the newest v_*/, so a build only gets that name once it is complete
	publish(appBaseDir, {downloadId, name}) {
		const version = getInstalledVersion(AppManager.getSteamInfPath(name));

		if(!version)
			throw new Error(`No PatchVersion in ${AppManager.getSteamInfPath(name)}, not publishing`);

		const target = `${appBaseDir}/v_${version}`;

		// Running servers link into it, so it is never emptied or replaced
		if(fs.existsSync(target))
			return console.log("%s version %s is already published", name, version);

		let oldVersion;

		try {
			oldVersion = execSync(`set -o pipefail; ls -td -- "${appBaseDir}"/v_*/ 2>/dev/null | head -n 1`, {
				shell: "/bin/bash",
				encoding: "utf8"
			});

			oldVersion = /(.+?)\n/.exec(oldVersion)[1];
		} catch {
			console.log("No previous version of %s found, skipping difflist", name);
		}

		const staging = `${appBaseDir}/.staging-v_${version}`;

		try {
			fs.rmSync(staging, {recursive: true, force: true});
			fs.mkdirSync(staging);
			execSync(`cp -rl "${appBaseDir}"/latest/* "${staging}"`);

			const tasks = cleanupScripts[downloadId];

			if(tasks) {
				console.log("Running cleanup script...");
				for(const task of tasks) {
					if(typeof task === "function") {
						task(staging);
					} else {
						execSync(`${task} || true`, {cwd: staging});
					}
				}
				console.log("Cleanup done!");
			}

			const missing = missingFiles(name, staging);

			if(missing.length)
				throw new Error(`${name} version ${version} has no ${missing.join(", ")}, not publishing`);

			// If there was a previous version build a difflist
			if(oldVersion) {
				execSync(
					`rsync --dry-run --del --recursive --out-format=\\>\\>\\>\\ %n "${staging}"/ "${oldVersion}" | ` +
					`grep -i '\\(>>>\\|deleting\\) .*[^/]' | ` +
					`sed 's#^\\(>>>\\|deleting\\) ##' > ` +
					`"${staging}/DIFF.txt"`
				);
			}

			fs.renameSync(staging, target);
		} catch(ex) {
			fs.rmSync(staging, {recursive: true, force: true});
			throw ex;
		}

		console.log("Published %s version %s", name, version);
		lastGameUpdate = Date.now();

		// Only keep the latest N versions stored
		execSync(`rm -r $(ls -td "${appBaseDir}"/v_*/ | tail -n+${keepCount + 1}) 2> /dev/null || true`);
	}
})

const manageMM = !!process.env.MM_VERSION?.trim?.();
const manageSM = !!process.env.SM_VERSION?.trim?.();

const addons = {
	latestMM: fs.existsSync("/repo/mm/version") ? fs.readFileSync("/repo/mm/version", "utf8") : "",
	latestSM: fs.existsSync("/repo/sm/version") ? fs.readFileSync("/repo/sm/version", "utf8") : ""
};

const baseUrlMM = `https://mms.alliedmods.net/mmsdrop/${process.env.MM_VERSION || "1.12"}`;
const baseUrlSM = `https://sm.alliedmods.net/smdrop/${process.env.SM_VERSION || "1.12"}`;

// Each add-on version is unpacked into its own directory, and /repo/mm and /repo/sm are symlinks to the
// active one: servers link through them, so replacing a symlink swaps a complete version in at once
const addonVersionsDir = `${repoDir}/.addons`;
const addonPrefix = {mm: "mmsource-", sm: "sourcemod-"};
const addonRequired = {mm: "addons/metamod", sm: "addons/sourcemod"};

function activateAddon(whatShort, name) {
	const active = `${repoDir}/${whatShort}`;
	const swap = `${repoDir}/.${whatShort}.swap`;
	let previous = null;

	try {
		previous = fs.readlinkSync(active);
	} catch(ex) {
		// EINVAL: a real directory, from before versions were kept apart
		if(ex.code === "EINVAL" && fs.readdirSync(active).length) {
			previous = `.addons/${addonPrefix[whatShort]}legacy-${Date.now()}`;
			// shortcut: servers booting in the instant between these two renames get no add-on, once per repository
			fs.renameSync(active, `${repoDir}/${previous}`);
		} else if(ex.code === "EINVAL") {
			fs.rmdirSync(active);
		} else if(ex.code !== "ENOENT") {
			throw ex;
		}
	}

	fs.rmSync(swap, {force: true});
	fs.symlinkSync(`.addons/${name}`, swap);
	fs.renameSync(swap, active);

	// The previous version stays for a manual rollback
	for(const dir of fs.readdirSync(addonVersionsDir)) {
		if(dir.startsWith(addonPrefix[whatShort]) && !dir.endsWith(".staging") && dir !== name && `.addons/${dir}` !== previous)
			fs.rmSync(`${addonVersionsDir}/${dir}`, {recursive: true, force: true});
	}
}

async function installAddon(whatShort, base, path) {
	if(!isAddonTarball(path) || !path.startsWith(addonPrefix[whatShort]))
		throw new Error(`Refusing suspicious addon filename: ${JSON.stringify(path)}`);

	const name = path.slice(0, -".tar.gz".length);
	const target = `${addonVersionsDir}/${name}`;
	const staging = `${target}.staging`;

	// Only complete versions get this name, so one kept from before is reused
	if(!fs.existsSync(target)) {
		fs.rmSync(staging, {recursive: true, force: true});
		fs.mkdirSync(staging, {recursive: true});

		try {
			// Bounded, because the next check waits for this one
			const res = await fetch(`${base}/${path}`, {signal: AbortSignal.timeout(1000 * 60 * 10)});
			// Refuse a redirect that downgrades to plaintext
			if(!res.ok || !res.url.startsWith("https:"))
				throw new Error(`HTTP ${res.status} from ${res.url} for ${base}/${path}`);

			await fs.promises.writeFile(`${staging}/${path}`, res.body);
			await execFileP("tar", ["xzf", `${staging}/${path}`, "--no-same-owner", "-C", staging]);
			fs.rmSync(`${staging}/${path}`);

			if(!fs.existsSync(`${staging}/${addonRequired[whatShort]}`))
				throw new Error(`${path} has no ${addonRequired[whatShort]}, not installing it`);

			// Scripting folder isnt needed on the server
			fs.rmSync(`${staging}/addons/sourcemod/scripting`, {recursive: true, force: true});

			// World-readable so server containers on any UID can read; only the watchdog writes.
			await execFileP("chmod", ["-R", "a+rX,u+w,go-w", staging]);

			fs.writeFileSync(`${staging}/version`, path);
			fs.renameSync(staging, target);
		} catch(ex) {
			fs.rmSync(staging, {recursive: true, force: true});
			throw ex;
		}
	}

	activateAddon(whatShort, name);
}

function checkAppUpdates() {
	for(let app of apps)
		app.updateCheck();
}

function logStartup() {
	console.log("Watchdog starting, checking %s every %ss, keeping %s versions per app",
		updateCheckUrl.split("/ISteamApps")[0], checkInterval / 1000, keepCount);

	for(const {app, latestVersion} of apps)
		console.log("  %s: download appid %s, version appid %s, installed version %s",
			app.name, app.downloadId, app.versionId, latestVersion || "none");

	console.log("  Metamod: %s", manageMM
		? `${process.env.MM_VERSION} from ${baseUrlMM} (installed ${addons.latestMM || "none"})`
		: "not managed, set MM_VERSION to enable");

	console.log("  Sourcemod: %s", manageSM
		? `${process.env.SM_VERSION} from ${baseUrlSM} (installed ${addons.latestSM || "none"})`
		: "not managed, set SM_VERSION to enable");
}

logStartup();

if(keepCount < 2)
	console.warn("KEEPCOUNT %d removes the previous version as soon as a new one is published, keep at least 2", keepCount);
if(checkInterval < 60000)
	console.warn("CHECK_INTERVAL %ds is likely to hit the update check's rate limit", checkInterval / 1000);

// SteamCMD installs into the container instead when it cannot write here, so stop before that
for(const dir of apps.map(({app}) => app.name)) {
	const probe = `${repoDir}/${dir}/.write-test`;

	try {
		fs.mkdirSync(`${repoDir}/${dir}`, {recursive: true});
		fs.writeFileSync(probe, "");
		fs.rmSync(probe);
	} catch(ex) {
		console.error("Cannot write to %s/%s (%s), it must be writable by UID %d", repoDir, dir, ex.code, process.getuid());
		process.exit(1);
	}
}

for(const {app, latestVersion} of apps) {
	const appDir = `${repoDir}/${app.name}`;

	// Left behind when the watchdog died mid-publication
	for(const staging of fs.readdirSync(appDir).filter(name => name.startsWith(".staging-"))) {
		console.log("Removing unfinished publication %s/%s", appDir, staging);
		fs.rmSync(`${appDir}/${staging}`, {recursive: true, force: true});
	}

	const installed = getInstalledVersion(AppManager.getSteamInfPath(app.name));

	if(installed && !latestVersion)
		console.log("%s version %s was never published, downloading it again to publish it", app.name, installed);

	const missing = latestVersion ? missingFiles(app.name, `${appDir}/v_${latestVersion}`) : [];

	if(missing.length)
		console.warn("%s/v_%s has no %s, delete it to have it published again", appDir, latestVersion, missing.join(", "));
}

// Left behind when the watchdog died mid-installation
for(const dir of fs.existsSync(addonVersionsDir) ? fs.readdirSync(addonVersionsDir) : [])
	if(dir.endsWith(".staging"))
		fs.rmSync(`${addonVersionsDir}/${dir}`, {recursive: true, force: true});

for(const whatShort of ["mm", "sm"])
	fs.rmSync(`${repoDir}/.${whatShort}.swap`, {force: true});

setInterval(checkAppUpdates, checkInterval);
checkAppUpdates();

async function checkAddonUpdates(initial) {
	// Check for addon updates up to 2 days after a game update
	let doCheck = initial || (Date.now() - lastGameUpdate < 1000 * 60 * 60 * 24 * 2);

	if(!doCheck) {
		// Check if SM / MM even exist at all, if not we should download latest ofc.
		const dirEmpty = (dir) => !fs.existsSync(dir) || !fs.readdirSync(dir).length;
		doCheck = dirEmpty("/repo/sm/") || dirEmpty("/repo/mm/");

		if(!doCheck)
			return;
	}

	const [metaMM, metaSM] = await Promise.allSettled([
		manageMM && getText(`${baseUrlMM}/mmsource-latest-linux`),
		manageSM && getText(`${baseUrlSM}/sourcemod-latest-linux`)
	]);

	if(metaMM.status === "rejected")
		console.error("Metamod update check failed:", metaMM.reason);
	if(metaSM.status === "rejected")
		console.error("Sourcemod update check failed:", metaSM.reason);

	const latestMM = metaMM.value, latestSM = metaSM.value;
	const downloads = [];

	if(latestMM && latestMM !== addons.latestMM) {
		downloads.push(installAddon("mm", baseUrlMM, latestMM).then(() => {
			addons.latestMM = latestMM;
			console.log("Updated Metamod to `%s`", latestMM);
		}).catch((err) => {
			console.error("Failed to Update / Download Metamod!", err);
		}));
	}

	if(latestSM && latestSM !== addons.latestSM) {
		downloads.push(installAddon("sm", baseUrlSM, latestSM).then(() => {
			addons.latestSM = latestSM;
			console.log("Updated Sourcemod to `%s`", latestSM);
		}).catch((err) => {
			console.error("Failed to Update / Download Sourcemod!", err);
		}));
	}

	await Promise.all(downloads);
}

let addonCheckRunning = false;

// Overlapping checks would download into the same temporary paths
async function runAddonUpdates(initial) {
	if(addonCheckRunning)
		return;

	addonCheckRunning = true;
	await checkAddonUpdates(initial).catch((err) => {
		console.error("Addon update check failed:", err);
	});
	addonCheckRunning = false;
}

setInterval(runAddonUpdates, 1000 * 60 * 10);
runAddonUpdates(true);

/*
	This system was initially supposed to rebuild a server image and re-create server containers
	using the new image... Until I realized how much of an overhead that is and how its possible in
	a (IMO) better fashion (this)
*/

// (async() => {


// 	docker.listContainers({
// 		all: true,
// 		/*filters: [
// 			{
// 				ancestor: `srcds-${appId}:latest` //?
// 			}
// 		]*/
// 	}, async(err, containers) => {
// 		if(err)
// 			return;

// 		for(let container of containers) {
// 			if(container.Names.some(name => name === "/CLONEME")) {
// 				/** @type {Dockerode.ContainerInspectInfo} */
// 				const inspect = await docker.getContainer(container.Id).inspect();

// 				const cloneCfg = {
// 					...inspect.Config,
// 					name: inspect.Name + "-CLONE",
// 					HostConfig: inspect.HostConfig
// 				};

// 				//delete cloneCfg.Hostname;

// 				//await docker.createContainer(cloneCfg);

// 				// console.log(await (new SrcdsContainer(container.Id)).iniVersion());

// 				//console.log(JSON.stringify(inspect, null, 2));

// 				break;
// 			}
// 		}
// 	});
// })();