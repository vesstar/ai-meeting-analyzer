import {readFileSync, mkdirSync, writeFileSync} from "node:fs";
import {createServer} from "node:http";
import handler from "../api/pro.js";

const html = readFileSync("meeting_analyzer/index.html", "utf8")
  .replace('<html lang="ru">', '<html lang="ru" data-pro="true">');
if (!html.includes('data-pro="true"')) throw Error("Missing Pro page marker");
if (process.argv.includes("--serve")) {
  createServer(async (req, res) => {
    if (req.url === "/") {
      res.setHeader("Content-Type", "text/html; charset=utf-8");
      return res.end(html);
    }
    if (req.url.split("?")[0] === "/api/pro") return handler(req, res);
    res.writeHead(404).end();
  }).listen(8100, "127.0.0.1", () => console.log("Pro http://127.0.0.1:8100"));
} else {
  mkdirSync("dist", {recursive: true});
  writeFileSync("dist/index.html", html);
}
