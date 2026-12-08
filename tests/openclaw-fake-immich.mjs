// Immich's smart search and previews, as far as immich_search uses them, on
// the loopback of the agent's container: openclaw-config-contract.py runs an
// agent turn against it to see the photos sent without another model step.
import { createServer } from "node:http";

const PORT = Number(process.argv[2]);
const FOUND = ["s1", "s2", "s3"].map((id, index) => ({
  id,
  type: "IMAGE",
  localDateTime: `2024-07-1${index}T10:00:00.000Z`,
  exifInfo: { city: "Biarritz", country: "France" },
}));
// The smallest JPEG a channel would accept.
const JPEG = Buffer.from(
  "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5" +
    "PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAABAAAAAAAAAAAAAAAAAAAACP/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AVN//2Q==",
  "base64",
);

createServer((req, res) => {
  req.resume();
  req.on("end", () => {
    const { pathname } = new URL(req.url, "http://immich");
    if (pathname === "/api/search/smart") {
      res.writeHead(200, { "content-type": "application/json" });
      return res.end(JSON.stringify({ assets: { items: FOUND } }));
    }
    if (pathname.endsWith("/thumbnail")) {
      res.writeHead(200, { "content-type": "image/jpeg" });
      return res.end(JPEG);
    }
    res.writeHead(404);
    return res.end();
  });
}).listen(PORT, "127.0.0.1");
