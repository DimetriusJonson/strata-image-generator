/**
 * MCP-сервер Strata (strata-image).
 *
 * Это MCP-сервер (stdio, JSON-RPC), который добавляет инструменты для
 * генерации и редактирования изображений через локальный Strata API
 * (модель qwen-image-2.1-turbo):
 *   - generate_strata_image — генерация изображения по промпту;
 *   - edit_strata_image — редактирование одного или нескольких
 *     изображений с диска (image_path — строка или массив путей,
 *     максимум 10; обращается к /v1/images/edits, т.е. через
 *     edits_proxy.py).
 * Результаты сохраняются на диск в указанном пути.
 */
import fs from "node:fs";
import fsp from "node:fs/promises";
import http from "node:http";
import https from "node:https";
import path from "node:path";
import readline from "node:readline";

const BASE_URL = process.env.STRATA_BASE_URL || "http://shzai:8095/v1";
const EDIT_BASE_URL = process.env.STRATA_EDIT_BASE_URL || "http://shzai:8095/v1";
const API_KEY = process.env.STRATA_API_KEY || "";
const LOG_FILE = process.env.STRATA_MCP_LOG || "/tmp/strata-image-mcp.log";

function log(level, message, data) {
  const line = JSON.stringify({
    ts: new Date().toISOString(),
    pid: process.pid,
    level,
    message,
    ...(data !== undefined ? { data } : {})
  }) + "\n";
  process.stderr.write(line);
  try {
    fs.appendFileSync(LOG_FILE, line, "utf8");
  } catch (e) {
    process.stderr.write(`LOG_WRITE_ERR: ${e.message}\n`);
  }
}

function extractApiError(data) {
  if (!data || typeof data !== "object") return null;
  if (data.error) {
    if (typeof data.error === "string") return data.error;
    const msg = data.error.message || JSON.stringify(data.error);
    const meta = [data.error.type, data.error.code].filter(Boolean).join("/");
    return meta ? `[${meta}] ${msg}` : msg;
  }
  if (data.detail) {
    return typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail);
  }
  return null;
}

function getMimeType(filePath) {
  const ext = path.extname(filePath).toLowerCase();
  if (ext === ".jpg" || ext === ".jpeg") return "image/jpeg";
  if (ext === ".webp") return "image/webp";
  return "image/png";
}

function validateSize(size) {
  const match = /^(\d+)x(\d+)$/i.exec(String(size).trim());
  if (!match) {
    throw new Error(`Invalid size "${size}". Expected format WxH (e.g., 1024x1024).`);
  }
  const w = Number(match[1]);
  const h = Number(match[2]);
  const isValid = (n) => n >= 256 && n <= 2048 && n % 32 === 0;
  if (!isValid(w) || !isValid(h)) {
    throw new Error(
      `Invalid size "${size}": width and height must each be a multiple of 32 from 256 to 2048 (e.g., 512x512, 1024x1024, 1024x768).`
    );
  }
}

// Суммарное ожидание ответа Strata — 15 минут (не больше таймаута прокси
// до upstream: httpx 900s в edits_proxy.py).
// Реализовано на node:http, а не на fetch(): fetch в Node построен на
// undici, у которого есть собственные headersTimeout/bodyTimeout (по
// умолчанию 300s каждый), не настраиваемые через опции fetch() — из-за
// них долгие генерации обрывались с UND_ERR_HEADERS_TIMEOUT раньше,
// чем срабатывал AbortSignal.timeout. У node:http встроенных таймаутов
// нет, поэтому собственный дедлайн задаётся здесь.
const REQUEST_TIMEOUT_MS = 900_000;

function postJson(url, payload) {
  return new Promise((resolve, reject) => {
    const target = new URL(url);
    const body = Buffer.from(JSON.stringify(payload), "utf8");
    const transport = target.protocol === "https:" ? https : http;
    let settled = false;
    let timer;
    const finish = (fn, arg) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      fn(arg);
    };
    const req = transport.request(
      target,
      {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "Content-Length": body.length,
          ...(API_KEY ? { Authorization: `Bearer ${API_KEY}` } : {})
        }
      },
      (res) => {
        const chunks = [];
        res.on("data", (chunk) => chunks.push(chunk));
        res.on("end", () =>
          finish(resolve, {
            status: res.statusCode,
            text: Buffer.concat(chunks).toString("utf8")
          })
        );
        res.on("error", (err) => finish(reject, err));
      }
    );
    timer = setTimeout(() => {
      const err = new Error(`Strata request timed out after ${REQUEST_TIMEOUT_MS} ms`);
      err.code = "ETIMEDOUT";
      req.destroy(err);
    }, REQUEST_TIMEOUT_MS);
    req.on("error", (err) => finish(reject, err));
    req.end(body);
  });
}

// В логах не показываем base64 целиком: только начало данных и размер в байтах.
const B64_LOG_HEAD_CHARS = 8;

function summarizeBase64Image(value) {
  if (typeof value !== "string") return value;
  const commaIdx = value.indexOf(",");
  const header = commaIdx >= 0 ? value.slice(0, commaIdx + 1) : "";
  const b64 = commaIdx >= 0 ? value.slice(commaIdx + 1) : value;
  const bytes = Buffer.from(b64, "base64").length;
  return `${header}${b64.slice(0, B64_LOG_HEAD_CHARS)}... (${bytes} bytes)`;
}

function summarizeImagePayload(image) {
  return Array.isArray(image) ? image.map(summarizeBase64Image) : summarizeBase64Image(image);
}

async function callStrataImageApi(url, payload, outPath) {
  const start = Date.now();
  const logPayload = payload.image
    ? { ...payload, image: summarizeImagePayload(payload.image) }
    : payload;

  log("info", "Sending HTTP request to Strata", { url, payload: logPayload });

  const res = await postJson(url, payload);
  const rawText = res.text;
  const durationMs = Date.now() - start;

  let data = null;
  try {
    data = JSON.parse(rawText);
  } catch {
    log("error", "Strata returned non-JSON body", { status: res.status, durationMs, body: rawText.slice(0, 1000) });
    throw new Error(`Strata HTTP ${res.status} (non-JSON): ${rawText.slice(0, 300)}`);
  }

  const apiErr = extractApiError(data);
  const ok = res.status >= 200 && res.status < 300;
  if (!ok || apiErr) {
    log("error", "Strata API error", { status: res.status, durationMs, error: apiErr, raw: data });
    throw new Error(`Strata error (HTTP ${res.status}): ${apiErr || rawText.slice(0, 500)}`);
  }

  const b64 = data?.data?.[0]?.b64_json;
  log("info", "Strata HTTP response received", {
    status: res.status,
    durationMs,
    hasB64: Boolean(b64),
    b64Length: b64 ? b64.length : 0
  });

  if (!b64) {
    throw new Error(`No b64_json in Strata response: ${rawText.slice(0, 300)}`);
  }

  const fullPath = path.resolve(outPath);
  await fsp.mkdir(path.dirname(fullPath), { recursive: true });
  await fsp.writeFile(fullPath, Buffer.from(b64, "base64"));

  log("info", "Image written to disk", { fullPath });
  return fullPath;
}

const rl = readline.createInterface({ input: process.stdin });
const send = (msg) => process.stdout.write(JSON.stringify(msg) + "\n");

log("info", "MCP server started", { BASE_URL, EDIT_BASE_URL, hasApiKey: Boolean(API_KEY), LOG_FILE, cwd: process.cwd() });

const SIZE_PROPERTY = {
  type: "string",
  default: "1024x1024",
  description: "Image dimensions WxH. Both width and height must be multiples of 32 from 256 to 2048 (e.g., 512x512, 1024x1024, 1024x768)."
};

rl.on("line", async (line) => {
  if (!line.trim()) return;
  let req;
  try {
    req = JSON.parse(line);
  } catch (err) {
    log("warn", "Invalid JSON on stdin", { line: line.slice(0, 200), error: err.message });
    return;
  }

  log("debug", "Incoming RPC request", { id: req.id, method: req.method, params: req.params });

  if (req.method === "notifications/initialized") return;

  if (req.method === "initialize") {
    return send({
      jsonrpc: "2.0",
      id: req.id,
      result: {
        protocolVersion: "2024-11-05",
        capabilities: { tools: {} },
        serverInfo: { name: "strata-image", version: "1.2.0" }
      }
    });
  }

  if (req.method === "tools/list") {
    return send({
      jsonrpc: "2.0",
      id: req.id,
      result: {
        tools: [
          {
            name: "generate_strata_image",
            description: "Generate a PNG image using local Strata qwen-image-2.1-turbo and save it to disk.",
            inputSchema: {
              type: "object",
              properties: {
                prompt: { type: "string" },
                path: { type: "string" },
                size: SIZE_PROPERTY,
                steps: { type: "number", default: 8 },
                seed: { type: "number" }
              },
              required: ["prompt", "path"]
            }
          },
          {
            name: "edit_strata_image",
            description: "Edit one or more existing images on disk using local Strata qwen-image-2.1-turbo and save the result to disk. Pass an array of paths (up to 10) to edit multiple images at once.",
            inputSchema: {
              type: "object",
              properties: {
                image_path: {
                  description: "Path to the source image on disk, or an array of paths (max 10) for multiple images.",
                  oneOf: [
                    { type: "string" },
                    { type: "array", items: { type: "string" }, maxItems: 10 }
                  ]
                },
                prompt: { type: "string", description: "Editing instructions." },
                path: { type: "string", description: "Destination path for the edited image." },
                size: SIZE_PROPERTY,
                steps: { type: "number" },
                seed: { type: "number" }
              },
              required: ["image_path", "prompt", "path"]
            }
          }
        ]
      }
    });
  }

  if (req.method === "tools/call") {
    const toolName = req.params?.name;
    try {
      if (toolName === "generate_strata_image") {
        const { prompt, path: outPath, size = "1024x1024", steps = 8, seed } = req.params.arguments || {};
        validateSize(size);

        const url = `${BASE_URL}/images/generations`;
        const payload = {
          model: "qwen-image-2.1-turbo",
          prompt,
          size,
          steps,
          response_format: "b64_json",
          ...(seed !== undefined ? { seed } : {})
        };

        const fullPath = await callStrataImageApi(url, payload, outPath);
        return send({
          jsonrpc: "2.0",
          id: req.id,
          result: { content: [{ type: "text", text: `Generated image saved to ${fullPath}` }] }
        });
      }

      if (toolName === "edit_strata_image") {
        const { image_path: imagePath, prompt, path: outPath, size = "1024x1024", steps, seed } = req.params.arguments || {};
        validateSize(size);

        const inputPaths = Array.isArray(imagePath) ? imagePath : [imagePath];
        if (!inputPaths.length || inputPaths.some((p) => typeof p !== "string" || !p)) {
          throw new Error("Missing or empty 'image_path' argument");
        }
        if (inputPaths.length > 10) {
          throw new Error("Too many images: at most 10");
        }

        const dataUris = [];
        for (const inputPath of inputPaths) {
          const resolvedInputPath = path.resolve(inputPath);
          const fileBuffer = await fsp.readFile(resolvedInputPath);
          const mimeType = getMimeType(resolvedInputPath);
          dataUris.push(`data:${mimeType};base64,${fileBuffer.toString("base64")}`);
        }

        const url = `${EDIT_BASE_URL}/images/edits`;
        const payload = {
          model: "qwen-image-2.1-turbo",
          image: dataUris,
          prompt,
          n: 1,
          size,
          response_format: "b64_json",
          ...(steps !== undefined ? { steps } : {}),
          ...(seed !== undefined ? { seed } : {})
        };

        const fullPath = await callStrataImageApi(url, payload, outPath);
        return send({
          jsonrpc: "2.0",
          id: req.id,
          result: { content: [{ type: "text", text: `Edited image saved to ${fullPath}` }] }
        });
      }

      throw new Error(`Unknown tool: ${toolName}`);
    } catch (err) {
      const cause = err?.cause ? {
        code: err.cause.code,
        errno: err.cause.errno,
        syscall: err.cause.syscall,
        address: err.cause.address,
        port: err.cause.port,
        message: err.cause.message
      } : undefined;
      log("error", `${toolName || "tool"} failed`, { error: String(err.message || err), cause });
      return send({
        jsonrpc: "2.0",
        id: req.id,
        result: {
          isError: true,
          content: [{ type: "text", text: `${err.message}${cause?.code ? ` (${cause.code}: ${cause.message})` : ""}` }]
        }
      });
    }
  }
});
