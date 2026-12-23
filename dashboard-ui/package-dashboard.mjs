import { cpSync, rmSync } from "node:fs";

const target = new URL("../control_plane/dist/", import.meta.url);
rmSync(target, { recursive: true, force: true });
cpSync(new URL("./dist/", import.meta.url), target, { recursive: true });
