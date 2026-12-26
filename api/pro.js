const {randomUUID, timingSafeEqual} = require("node:crypto");

const active = ["queued", "downloading", "transcribing", "summarizing"];
const bucket = "/storage/v1/object/upload/sign/meeting-uploads/";
function requireThat(ok, detail, status = 400) {
  if (!ok) throw Object.assign(new Error(detail), {status});
}
function uuid(value) {
  requireThat(typeof value === "string" && /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(value),
    "Некорректный идентификатор.");
  return value;
}
function client() {
  const url = (process.env.SUPABASE_URL || "").replace(/\/$/, "");
  const apikey = process.env.SUPABASE_SECRET_KEY;
  requireThat(/^https:\/\/[a-z0-9-]+\.supabase\.co$/.test(url) && apikey?.startsWith("sb_secret_"),
    "Настройте Supabase на сервере.", 503);
  return async (resource, params = {}, method = "GET", data) => {
    const storage = resource.startsWith(bucket);
    const path = storage ? resource : "/rest/v1/" + resource;
    const response = await fetch(url + path + "?" + new URLSearchParams(params), {
      method, redirect: "error", signal: AbortSignal.timeout(15000),
      headers: {apikey, "Content-Type": "application/json", Prefer: "return=representation"},
      body: JSON.stringify(data)
    });
    requireThat(response.status !== 409, "Запись уже в очереди. Откройте её в списке.", 409);
    requireThat(response.ok, "Не удалось обратиться к Supabase. Проверьте настройки проекта.", 502);
    const value = await response.json();
    if (storage) return {upload: url + path + "?token=" + encodeURIComponent(value.token)};
    return value;
  };
}

async function history(db) {
  const [workers, meetings, jobs] = await Promise.all([
    db("meeting_worker", {select:"last_seen_at"}),
    db("meetings", {select:"id,filename,created_at,source,meeting_results(engine,status)", order:"created_at.desc"}),
    db("meeting_jobs", {select:"id,meeting_id,filename,source,created_at,status,error,engine", order:"created_at.desc"})
  ]);
  const items = meetings.map(({meeting_results: results, ...m}) => {
    const running = jobs.find(j => j.meeting_id === m.id && active.includes(j.status));
    const status = running?.status || (results.some(r => r.status === "processing") ? "summarizing"
      : results.some(r => r.status === "ready") ? "ready" : "error");
    return {...m, status, revision: JSON.stringify(results)};
  });
  for (const job of jobs) {
    if (!job.meeting_id) items.push({...job, pending:true, filename:job.filename || "Видео с Яндекс Диска"});
  }
  items.sort((a,b) => Date.parse(b.created_at) - Date.parse(a.created_at));
  const age = Date.now() - Date.parse(workers[0]?.last_seen_at);
  return {items, online: Math.abs(age) < 65000, jobs: jobs.map(({id,meeting_id,status,error}) =>
    ({id,meeting_id,status,error}))};
}

async function bodyOf(req) {
  requireThat(req.headers["content-type"]?.split(";")[0] === "application/json", "Нужен JSON.");
  if (req.body !== undefined) return req.body;
  let raw = "";
  req.setEncoding("utf8");
  for await (const part of req) {
    raw += part;
    requireThat(raw.length <= 8192, "Слишком большой запрос.", 413);
  }
  return JSON.parse(raw);
}

async function route(req) {
  const code = process.env.MEETING_ACCESS_CODE;
  requireThat(code?.length >= 24, "Настройте код входа на сервере.", 503);
  const token = Buffer.from(req.headers.authorization || "");
  const expected = Buffer.from("Bearer " + code);
  requireThat(token.length === expected.length && timingSafeEqual(token, expected), "Проверьте код входа.", 401);
  const db = client();
  const query = new URL(req.url, "http://localhost").searchParams;
  const action = query.get("action");
  if (req.method === "GET" && action === "list") return history(db);
  if (req.method === "GET" && action === "detail") {
    const [row] = await db("meetings", {id:"eq."+uuid(query.get("id")),
      select:"id,filename,source,created_at,meeting_results(*)"});
    requireThat(row, "Встреча не найдена.", 404);
    const {meeting_results, ...meeting} = row;
    return {...meeting, results:Object.fromEntries(meeting_results.map(r => [r.engine,r]))};
  }
  if (req.method === "DELETE") {
    const id = "eq."+uuid(query.get("id"));
    if (action === "dismiss") {
      const deleted = await db("meeting_jobs", {id, status:"eq.error", storage_path:"is.null",
        meeting_id:"is.null",select:"id"}, "DELETE");
      requireThat(deleted.length, "Дождитесь очистки временного файла.", 409);
    } else {
      requireThat(action === "detail", "Неизвестное действие.");
      const [busy,processing] = await Promise.all([
        db("meeting_jobs",{meeting_id:id,status:"in.("+active.join(",")+")",select:"id"}),
        db("meeting_results",{meeting_id:id,status:"eq.processing",select:"engine"})
      ]);
      requireThat(!busy.length && !processing.length, "Дождитесь завершения обработки.",409);
      await db("meetings",{id,select:"id"},"DELETE");
    }
    return {ok:true};
  }
  requireThat(req.method === "POST", "Неизвестный запрос.",405);
  const data = await bodyOf(req);
  const {engine,model,filename} = data;
  requireThat(["local","openai"].includes(engine) && ["gpt-6-sol","gpt-6-luna"].includes(model),
    "Проверьте модель и движок.");
  if (action === "summary") {
    const rows = await db("meeting_results", {meeting_id:"eq."+uuid(data.id),engine:"eq."+engine,
      status:"eq.error",transcript:"not.is.null",select:"meeting_id"}, "PATCH",
      {model,status:"processing",error:null});
    requireThat(rows.length, "Повтор конспекта сейчас недоступен.",409);
    return {ok:true};
  }
  const job = {model,engine};
  if (action === "disk") {
    const match = typeof data.url === "string" && data.url.length <= 2048 &&
      /^(https:\/\/(?:disk\.yandex\.(?:ru|com)|yadi\.sk)\/[id]\/[a-zA-Z0-9_-]+)\/?(?:[?#].*)?$/.exec(data.url);
    requireThat(match, "Вставьте публичную HTTPS-ссылку на файл Яндекс Диска.");
    Object.assign(job,{source:"yandex",yandex_url:match[1]});
  } else {
    requireThat(["sign","enqueue"].includes(action), "Неизвестное действие.");
    const ext = typeof filename === "string" && filename.length <= 255 &&
      /^[^/\\\x00-\x1f]+\.(mp4|webm)$/i.exec(filename);
    requireThat(ext && Number.isInteger(data.size) && data.size > 0 && data.size <= 50000000,
      "Выберите файл MP4 или WebM до 50 МБ.");
    requireThat(typeof data.digest === "string" && /^[a-f0-9]{64}$/.test(data.digest),
      "Обновите страницу и выберите файл повторно.");
    // The unique storage_path also prevents two simultaneous submissions.
    const key = data.digest + "-" + engine;
    const storage_path = key + "." + ext[1].toLowerCase();
    const [matches, waiting] = await Promise.all([
      db("meetings", {digest:"eq."+data.digest, select:"id,meeting_results(engine,status)"}),
      db("meeting_jobs", {storage_path:"like."+data.digest+"-*",
        status:"in.("+active.join(",")+")",select:"id,engine,status"})
    ]);
    const [existing] = matches;
    if (data.meetingId) {
      requireThat(existing?.id === uuid(data.meetingId), "Выберите исходный файл именно этой встречи.");
    }
    const previous = existing?.meeting_results.find(r => r.engine === engine);
    if (previous && previous.status !== "error") {
      return {duplicate:true, id:existing.id, status:previous.status, engine};
    }
    const pending = waiting.find(j => j.engine === engine);
    if (pending) return {duplicate:true, pending:true, id:pending.id, status:pending.status, engine};
    if ((existing || waiting.length) && data.confirmed !== true) {
      requireThat(action === "sign", "Подтвердите повторный анализ.", 409);
      return {confirmationRequired:true};
    }
    if (action === "sign") {
      return {id:randomUUID(),...await db(bucket+storage_path,{},"POST",{})};
    }
    Object.assign(job,{id:uuid(data.id),source:"manual",filename,storage_path});
  }
  const [created] = await db("meeting_jobs",{select:"id,status"},"POST",job);
  return created;
}

module.exports = async function handler(req,res) {
  res.setHeader("Cache-Control","no-store");
  res.setHeader("Content-Type","application/json; charset=utf-8");
  try {
    res.end(JSON.stringify(await route(req)));
  } catch (error) {
    res.statusCode = error.status || 502;
    res.end(JSON.stringify({detail:error.status ? error.message : "Ошибка связи с сервером. Повторите попытку."}));
  }
};
