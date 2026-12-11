import assert from "node:assert/strict";
import test from "node:test";
import { scrubHome } from "../deepseek-plugin/report-scrub.mjs";

const slash = String.fromCharCode(92);
const userRoot = (drive, user) => drive + ":" + slash + "Users" + slash + user;

test("scrubs configured Windows home paths regardless of case and separators", () => {
  const home = userRoot("C", "Mixed");
  const windowsPath = ["c:", "users", "MiXeD", "AppData", "report.json"].join("/");
  assert.equal(
    scrubHome(windowsPath, home),
    "<HOME>/AppData/report.json",
  );
});

test("scrubs configured POSIX homes with case-sensitive matching", () => {
  const home = ["/", "Users", "MiXeD"].join("/");
  const homePath = home + "/cache/report.json";
  const sibling = home + "2/cache/report.json";

  assert.equal(scrubHome(homePath, home), "<HOME>/cache/report.json");
  assert.equal(scrubHome(sibling, home), sibling);
});

test("scrubs Windows short profile aliases recursively", () => {
  const report = {
    corrections_leg: {
      state: {
        storePathUsed:
          userRoot("C", "RUNNER~1") + slash + "AppData" + slash + "store.sqlite",
      },
    },
  };
  const home = userRoot("C", "runneradmin");

  assert.deepEqual(scrubHome(report, home), {
    corrections_leg: {
      state: {
        storePathUsed: "<HOME>" + slash + "AppData" + slash + "store.sqlite",
      },
    },
  });
});

test("preserves browser strings, UNC paths, unrelated values and report shape", () => {
  const home = userRoot("C", "runneradmin");
  const browser = ["https:", "", "example.test", "Users", "runneradmin", "page"].join("/");
  const report = {
    sibling: home + "-backup" + slash + "store.sqlite",
    browser,
    unc: [slash, slash, "server", "Users", "runneradmin"].join(slash),
    ordinary: ["C:", "Program Files", "zmem"].join(slash),
    enabled: true,
    nested: [null, { value: "unchanged" }],
  };

  assert.deepEqual(scrubHome(report, home), report);
});
