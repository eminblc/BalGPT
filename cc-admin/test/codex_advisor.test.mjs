import { it } from "node:test";
import assert from "node:assert/strict";
import { createServer, connect } from "node:net";
import { mkdtempSync, rmSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { PassThrough } from "node:stream";
import { once } from "node:events";
import { loadConfig } from "../src/config.mjs";
import { buildServer } from "../src/server.mjs";
import { ClaudeCliRunner } from "../src/cli/runner.mjs";
import { CodexAdvisor, CODEX_SOCKET } from "../src/cli/codex_advisor.mjs";
import { serve, answerFrom } from "../deploy/worker.mjs";

const audit = {write() {}};
const sample = {sessionId:"a", message:"Boş alan ne kadar?", model:"başka", effort:"max", thinking:true};
const jsonl = (...events) => events.map(event=>JSON.stringify(event)).join("\n");
const reply = {type:"item.completed",item:{type:"agent_message",text:"Örnek rapor"}};
const end = {type:"turn.completed"};

function fixture(t) {
  const dir = mkdtempSync(join(tmpdir(),"cca-"));
  t.after(()=>rmSync(dir,{recursive:true,force:true}));
  return dir;
}

it("yalnız sunucu ayarıyla seçilir, tanımsız motorda Claude'a düşmez", t => {
  const dir=fixture(t);
  const build = engine => buildServer(loadConfig({
    CC_ADMIN_CONFIRM_SECRET:"x".repeat(36), CC_ADMIN_JWT_SECRET:"y".repeat(36),
    CC_ADMIN_CHAT_ENGINE:engine, CC_ADMIN_AUDIT_JOURNAL:"false", CC_ADMIN_STATE_DIR:dir,
    CC_ADMIN_WORKDIR:dir, CC_ADMIN_LOG_DIR:dir,
  }), {audit}).deps.runner;
  assert.ok(build(undefined) instanceof ClaudeCliRunner);
  assert.ok(build("codex") instanceof CodexAdvisor);
  assert.throws(()=>build("başka"),/CC_ADMIN_CHAT_ENGINE/);
});

it("soket yoksa istem göndermez", async () => {
  const runner=new CodexAdvisor({config:{timeoutMs:1000},audit,dial:()=>assert.fail()});
  runner.available=()=>false;
  await assert.rejects(runner.run(sample),{code:"unavailable"});
});

async function fixtureServer(t, execute) {
  const path=join(fixture(t),"sock");
  const server=createServer(socket=>serve(socket,execute));
  server.listen(path);
  await once(server,"listening");
  t.after(()=>server.close());
  const runner=new CodexAdvisor({config:{timeoutMs:2000},audit,dial:target=>{
    assert.equal(target,CODEX_SOCKET);
    return connect(path);
  }});
  runner.available=()=>true;
  return runner;
}

it("istem yalnız stdin ile gider, sabit model, yalıtılmış ortam, metin yanıt",async t=>{
  let observed;
  const runner=await fixtureServer(t,(bin,args,opts,finish)=>{
    const stdin=new PassThrough(); let prompt="";
    stdin.on("data",chunk=>prompt+=chunk);
    stdin.on("end",()=>{observed={bin,args,opts,prompt};finish(null,jsonl(reply,end));});
    return {stdin};
  });
  const result=await runner.run(sample);
  assert.match(result.answer,/Örnek rapor/);
  assert.equal(result.toolCalls,0);
  assert.match(observed.prompt,/Boş alan/);
  assert.equal(observed.bin,"/opt/cc-advisor/bin/codex");
  assert.deepEqual(Object.keys(observed.opts.env).sort(),["CODEX_HOME","HOME","LANG","PATH"]);
  assert.ok(observed.args.includes("gpt-6-luna") && observed.args.includes("read-only"));
  assert.ok(observed.args.includes("--ignore-user-config") && observed.args.includes("--ephemeral"));
  assert.doesNotMatch(observed.args.join(" "),/Boş alan|başka|max|bypass/);
  assert.equal(runner.activeCount,0);
});

it("aynı oturumu kilitler, toplu iptal ve zaman aşımında yer açar",async t=>{
  let aborted=0;
  let ready;
  const connected=new Promise(resolve=>{ready=resolve;});
  const runner=await fixtureServer(t,(_bin,_args,opts)=>{
    opts.signal.addEventListener("abort",()=>aborted++);
    ready();
    return {stdin:new PassThrough()};
  });
  const pending=runner.run(sample);
  await connected;
  await assert.rejects(runner.run(sample),{code:"session_busy"});
  assert.equal(runner.cancelAll(),1);
  await assert.rejects(pending,{code:"cancelled"});
  await assert.rejects(runner.run({...sample,timeoutMs:50}),{code:"timeout"});
  assert.ok(aborted>=1);
  assert.equal(runner.activeCount,0);
});

it("araç, yarım tur, boş yanıt, aşırı uzun girdi ve CLI hatasını reddeder", async t=>{
  const tool={type:"item.started",item:{type:"command_execution"}};
  for (const events of [[reply],[tool,reply,end],[end],[reply,end,reply]]) {
    assert.throws(()=>answerFrom(jsonl(...events)));
  }
  const runner=await fixtureServer(t,(_bin,_args,_opts,finish)=>{
    setImmediate(()=>finish(new Error("iç hata")));
    return {stdin:new PassThrough()};
  });
  await assert.rejects(runner.run({...sample,message:"x".repeat(65536)}),{code:"limit"});
  await assert.rejects(runner.run(sample), error=>!error.message.includes("iç hata"));
});

it("soket yereldir, işçi yönetim hesabı ve yönetim ortamını kullanmaz",()=>{
  const unit=readFileSync(new URL("../deploy/cc-admin-codex@.service",import.meta.url),"utf8");
  const socket=readFileSync(new URL("../deploy/cc-admin-codex.socket",import.meta.url),"utf8");
  for (const key of ["User=ccadvisor","NoNewPrivileges=yes","ProtectHome=yes","ProtectSystem=strict","StandardInput=socket"]) assert.ok(unit.includes(key));
  assert.doesNotMatch(unit,/^EnvironmentFile=/m);
  assert.ok(socket.includes("ListenStream="+CODEX_SOCKET));
  assert.match(socket,/SocketMode=0660/);
  assert.match(socket,/SocketGroup=ccadmin/);
});

for (const engine of ["codex","claude"]) {
  it(engine+" · yalnız öneri alınır, iki motor da yönetim ortamından ayrı çalışır",async t=>{
    let captured;
    const runner=await fixtureServer(t,(bin,args,opts,finish)=>{
      captured={bin,args,opts};
      const stdin=new PassThrough();
      stdin.resume();
      const text=JSON.stringify({answer:"deneme",action:"restart-bridge"});
      stdin.on("end",()=>finish(null,engine==="codex"
        ? jsonl({type:"item.completed",item:{type:"agent_message",text}},end)
        : JSON.stringify({type:"result",subtype:"success",is_error:false,result:text})));
      return {stdin};
    });
    const proposal=await runner.propose({...sample,engine,services:{}});
    assert.equal(proposal.action,"restart-bridge");
    assert.equal(captured.bin,"/opt/cc-advisor/bin/"+engine);
    assert.deepEqual(Object.keys(captured.opts.env).sort(),["CODEX_HOME","HOME","LANG","PATH"]);
    if(engine==="claude"){
      assert.ok(captured.args.includes("--strict-mcp-config"));
      assert.equal(captured.args[captured.args.indexOf("--tools")+1],"");
    }
  });
}
it("öneride komut alanı ya da fazladan hedef varsa reddedilir",async t=>{
  const runner=await fixtureServer(t,(_bin,_args,_opts,finish)=>{
    const stdin=new PassThrough();
    stdin.resume();
    const text=JSON.stringify({answer:"deneme",action:"restart-bridge",command:"fazladan"});
    stdin.on("end",()=>finish(null,jsonl({type:"item.completed",item:{type:"agent_message",text}},end)));
    return {stdin};
  });
  await assert.rejects(runner.propose({...sample,engine:"codex",services:{}}));
});

// İkili yollarını sabit ve sistem kullanıcısının özel kurulumundan seç.
it("özel npm öneki iki CLI'yi de işçinin bin dizinine kurar",()=>{
  const script=readFileSync(new URL("../deploy/managed.sh",import.meta.url),"utf8");
  assert.match(script,/npm install (?:-g|--global) --prefix "\$stage"/);
  for(const tool of ["claude","codex"])assert.ok(script.includes('"$stage/bin/'+tool+'" --version'));
  assert.doesNotMatch(script,/sudo npm/);
  const entry=readFileSync(new URL("../deploy/managed.conf",import.meta.url),"utf8");
  assert.match(entry,/CC_ADMIN_CHAT_ENGINE=managed-codex\n/);
  assert.match(entry,/server\.mjs --managed-only/);
});
