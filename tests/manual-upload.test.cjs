const test = require("node:test");
const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const vm = require("node:vm");
const handler = require("../api/pro.js");

// Run the actual file input and drag/drop handlers against the actual API,
// replacing only browser controls, Supabase and Storage.
test("manual comparisons require consent and a renamed queued file is blocked", async t => {
  const access = "local-test-only-no-credentials";
  process.env.MEETING_ACCESS_CODE = access;
  process.env.SUPABASE_URL = "https://test.supabase.co";
  process.env.SUPABASE_SECRET_KEY = "sb_secret_test";
  const jobs = [], prompts = [], uploads = [], signatures = [];
  const meeting = {id:crypto.randomUUID(), meeting_results:[{engine:"openai",status:"ready"}]};
  const bytes = Buffer.from("same bytes");
  const digest = Buffer.from(await crypto.subtle.digest("SHA-256",bytes)).toString("hex");
  t.mock.method(global, "fetch", async (url, options) => {
    const {pathname,searchParams} = new URL(url);
    if (pathname === "/rest/v1/meetings") {
      assert.equal(searchParams.get("digest"),"eq."+digest);
      return Response.json([meeting]);
    }
    if (pathname === "/rest/v1/meeting_jobs") {
      if (options.method === "POST") {
        jobs.push({...JSON.parse(options.body),status:"queued"});
        return Response.json(jobs);
      }
      assert.equal(searchParams.get("storage_path"),"like."+digest+"-*");
      return Response.json(jobs);
    }
    assert.ok(pathname.endsWith("/"+digest+"-local.mp4"));
    signatures.push(pathname);
    return Response.json({token:"test"});
  });
  let accept = false;
  const elements = {}, events = {};
  const document = {
    documentElement:{dataset:{pro:"true"}},
    createElement:()=>({}),
    getElementById:id=>elements[id] ??= {
      classList:{toggle(){},remove(){}}, append(){}, contains:()=>true
    }
  };
  const page = vm.createContext({
    crypto, document, setInterval(){},
    sessionStorage:{getItem(){},setItem(){},removeItem(){}},
    window:{
      confirm(message){prompts.push(message);return accept;},
      addEventListener(type,fn){events[type]=fn;}
    },
    fetch:async (url, options) => {
      if (options.method === "PUT") {
        uploads.push(url);
        return new Response("");
      }
      let response;
      const req = {url,method:options.method,body:JSON.parse(options.body),
        headers:{"content-type":"application/json",authorization:"Bearer "+access}};
      await handler(req,{setHeader(){},end(s){response=JSON.parse(s);}});
      return Response.json(response);
    }
  });
  const html = readFileSync("meeting_analyzer/index.html","utf8");
  vm.runInContext(html.split("<script>")[1].split("</script>")[0],page);
  elements.model.value = "gpt-6-sol";
  async function submit(name, drag=false) {
    const files = [{name,size:bytes.length,arrayBuffer:async()=>bytes}];
    if (drag) events.drop({preventDefault(){},target:elements.drop,dataTransfer:{files}});
    else {
      elements.file.files = files;
      elements.file.onchange();
    }
    for (let n=0; n<200 && elements.pick.disabled; n++) await new Promise(r=>setTimeout(r,5));
    assert.equal(elements.pick.disabled,false);
    return elements.notice.textContent;
  }
  elements.engine.value = "openai";
  assert.match(await submit("original.mp4"),/уже обработана/);
  assert.equal(prompts.length,0);
  elements.engine.value = "local";
  assert.match(await submit("original.mp4"),/Отменено/);
  assert.match(await submit("renamed.mp4",true),/Отменено/);
  assert.match(prompts[0],/Локальный комплект.*gpt-6-sol.*оплачиваются/);
  assert.deepEqual([signatures.length,uploads.length,jobs.length],[0,0,0]);
  accept = true;
  assert.match(await submit("original.mp4"),/В очереди/);
  assert.equal(jobs[0].storage_path,digest+"-local.mp4");
  assert.match(await submit("renamed.mp4"),/уже в очереди/);
  assert.match(await submit("copy.mp4",true),/уже в очереди/);
  assert.deepEqual([prompts.length,signatures.length,uploads.length,jobs.length],[3,1,1,1]);
});
