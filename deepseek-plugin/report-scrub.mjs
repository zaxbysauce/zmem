function escapeRegExp(value) {
  return value.replace(/[.*+?^|(){}[\]\\]/g, "\\$&");
}

function homeSpellings(homeDir) {
  if (!homeDir) return [];
  const windowsPath = /^[A-Za-z]:[\\/]/.test(homeDir);
  if (!windowsPath) return [{ value: homeDir, flags: "g" }];
  return [...new Set([
    homeDir,
    homeDir.replace(/\\/g, "/"),
    homeDir.replace(/\//g, "\\"),
  ])].map((value) => ({ value, flags: "gi" }));
}

function replaceConfiguredHome(value, spelling, flags) {
  const boundary = /(^|[\s"'=(:,])/;
  const escaped = escapeRegExp(spelling);
  const pattern = new RegExp(
    boundary.source + escaped + "(?=$|[\\\\/])",
    flags,
  );
  return value.replace(pattern, (_match, prefix) => prefix + "<HOME>");
}

function scrubString(value, homeDir) {
  let scrubbed = value;
  for (const { value: spelling, flags } of homeSpellings(homeDir)) {
    scrubbed = replaceConfiguredHome(scrubbed, spelling, flags);
  }

  const shortProfile =
    /(^|[\s"'=(:,])([A-Za-z]:[\\/](?:Users|home)[\\/][A-Za-z0-9_-]+~[0-9]+)(?=$|[\\/])/gi;
  return scrubbed.replace(shortProfile, (_match, boundary) => {
    return boundary + "<HOME>";
  });
}

export function scrubHome(value, homeDir = process.env.USERPROFILE
  || process.env.HOME || "") {
  if (typeof value === "string") return scrubString(value, homeDir);
  if (Array.isArray(value)) return value.map((item) => scrubHome(item, homeDir));
  if (value && typeof value === "object") {
    const scrubbed = {};
    for (const [key, item] of Object.entries(value)) {
      scrubbed[key] = scrubHome(item, homeDir);
    }
    return scrubbed;
  }
  return value;
}
