import { it } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { setTimeout as sleep } from "node:timers/promises";
import { loadConfig } from "../src/config.mjs";
import { buildServer } from "../src/server.mjs";
import { guardedMatcher, operation, ServiceOperations } from "../src/cli/service_operations.mjs";

async function fixture(t, mode = "managed-codex") {
  const dir = mkdtempSync(join(tmpdir(), "cc-managed-"));
  const config = loadConfig({
    CC_ADMIN_CHAT_ENGINE:mode, CC_ADMIN_INSTALL_DIR:fileURLToPath(new URL("../",import.meta.url)),
    CC_ADMIN_AUDIT_JOURNAL:"false", CC_ADMIN_BYPASS_CF:"true",
    CC_ADMIN_CLIENT_ID:"test-client", CC_ADMIN_CLIENT_SECRET:"t".repeat(36),
    CC_ADMIN_CONFIRM_SECRET:"x".repeat(36), CC_ADMIN_JWT_SECRET:"y".repeat(36),
    CC_ADMIN_CONFIRM_WAIT_SECONDS:"3", CC_ADMIN_CONFIRM_POLL_MS:"10",
    CC_ADMIN_PUBLIC_URL:"https://admin.example.test",
    CC_ADMIN_STATE_DIR:dir, CC_ADMIN_LOG_DIR:dir,
  });
  const messages=[], calls=[], models=[];
  const fake={status:"idle", delivered:true};
  const {server,deps}=buildServer(config,{notifier:{async send(s){messages.push(s);return fake.delivered;}}});
  deps.runner.advisor.propose=async req=>{
    models.push(req);
    return {answer:"öneri",action:req.message};
  };
  deps.runner.operations=new ServiceOperations(async (file,args,opts)=>{
    assert.equal(opts.shell,false);
    if(file==="/usr/bin/systemctl") return {stdout:"active"};
    if(args.at(-1)==="--local") return {stdout:fake.status};
    calls.push([file,...args]);
    return {stdout:""};
  });
  await new Promise(resolve=>server.listen(0,"127.0.0.1",resolve));
  t.after(async()=>{
    deps.runner.cancelAll();
    server.closeAllConnections();
    server.close();
    for(let i=0;i<50 && deps.runner.activeCount;i++) await sleep(10);
    rmSync(dir,{recursive:true,force:true});
  });
  const base="http://127.0.0.1:"+server.address().port;
  const token=deps.jwt.issue("test-client",["chat","jobs:read"]).token;
  async function call(path,body){
    const response=await fetch(base+path,{method:body?"POST":"GET",
      headers:{Authorization:"Bearer "+token,"Content-Type":"application/json"},body:JSON.stringify(body)});
    return response.json();
  }
  const ask=(message,model)=>call("/chat",{conversation_id:"same",message,model});
  async function until(id,predicate){
    for (let i=0;i<150;i++){
      const job=await call("/jobs/"+id);
      if(predicate(job))return job;
      if(job.status==="failed")throw new Error(JSON.parse(job.result).error);
      await sleep(10);
    }
    throw new Error("Koşul oluşmadı");
  }
  const pending=id=>until(id,job=>job.pending_confirm);
  const finished=(id,status="done")=>until(id,job=>job.status===status);
  const owner=()=>messages.findLast(s=>s.includes("https://admin.example.test/confirm/")).split("\n").at(-1);
  const decide=(url,action="approve")=>call(new URL(url).pathname+"/"+action,{});
  return {fake, models, calls, deps, ask, pending, finished, owner, decide, call};
}

for (const model of ["codex","claude"]) {
  it(model+" · tek onay yalnız Telegram'da, iş sahibine jeton çıkmaz",async t=>{
    const f=await fixture(t);
    const {job_id:id}=await f.ask("restart-bridge",model);
    const job=await f.pending(id);
    assert.equal(job.pending_confirm.tier,"CONFIRM");
    assert.equal(job.pending_confirm.url,"");
    assert.equal(f.models[0].engine,model);
    assert.equal(f.calls.length,0);
    assert.ok(!JSON.stringify(job).includes(f.owner()));
    assert.ok((await f.decide(f.owner())).satisfied);
    await f.finished(id);
    assert.deepEqual(f.calls,[["/usr/bin/sudo","-n","/usr/bin/systemctl","restart","personal-agent-bridge.service"]]);
  });

  it(model+" · iki farklı onay zorunlu, aynı bağlantı yeniden kullanılamaz",async t=>{
    const f=await fixture(t);
    const {job_id:id}=await f.ask("restart-backend",model);
    const job=await f.pending(id);
    const first=job.pending_confirm.url;
    const owner=f.owner();
    assert.equal(job.pending_confirm.tier,"BLOCK");
    assert.ok(first && owner && first!==owner);
    assert.ok(!JSON.stringify(job).includes(owner));
    assert.equal((await f.decide(first)).satisfied,false);
    assert.equal((await f.decide(first)).ok,false);
    assert.equal(f.calls.length,0);
    assert.equal((await f.decide(owner)).satisfied,true);
    await f.finished(id);
    assert.equal(f.calls.length,1);
    assert.equal(f.calls[0].at(-1),"personal-agent.service");
    assert.equal((await f.decide(owner)).ok,false);
  });
}
it("ret ve iptal eski bağlantıyı kapatır, aynı konuşmada sonraki işe taşımaz",async t=>{
  const f=await fixture(t);
  const first=await f.ask("restart-backend");
  const a=await f.pending(first.job_id);
  const owner=f.owner();
  await f.decide(owner,"reject");
  await f.finished(first.job_id,"failed");
  const second=await f.ask("restart-backend");
  const b=await f.pending(second.job_id);
  assert.notEqual(a.pending_confirm.fingerprint,b.pending_confirm.fingerprint);
  assert.equal((await f.decide(owner)).ok,false);
  await f.call("/jobs/"+second.job_id+"/cancel",{});
  await f.finished(second.job_id,"cancelled");
  assert.equal((await f.decide(b.pending_confirm.url)).ok,false);
  assert.equal(f.calls.length,0);
});
it("kapı kapanırsa veya executor meşgulse onay yeterli olmaz",async t=>{
  const f=await fixture(t);
  for(const condition of ["busy","unknown","closed"]){
    f.fake.status=condition;
    const {job_id:id}=await f.ask("restart-bridge");
    await f.pending(id);
    if(condition==="closed") f.deps.runner.gate={state:()=>({open:false})};
    await f.decide(f.owner());
    await f.finished(id,"failed");
  }
  assert.equal(f.calls.length,0);
});
it("varsayılan motoru kullanır, geçersiz işlem ve motor reddedilir",async t=>{
  const f=await fixture(t,"managed-claude");
  await f.finished((await f.ask("none")).job_id);
  assert.equal(f.models[0].engine,"claude");
  for (const input of [["other"],["restart-bridge extra"],["none","bad-engine"]]){
    await f.finished((await f.ask(...input)).job_id,"failed");
  }
  assert.equal(f.calls.length,0);
});
it("kural daha sıkıysa düşürülemez, hedef değiştirilemez",()=>{
  const op=operation("restart-bridge");
  const matcher=guardedMatcher({evaluate:()=>({tier:"BLOCK",matches:[]})},op);
  assert.equal(matcher.evaluate({tool_name:"Bash",tool_input:{command:op.command}}).tier,"BLOCK");
  assert.throws(()=>matcher.evaluate({tool_name:"Bash",tool_input:{command:"başka"}}));
});

it("Telegram yokken tek onay çağırana verilmez, zaman aşımı işlem yapmaz",async t=>{
  const f=await fixture(t);
  f.fake.delivered=false;
  f.deps.runner.timeout=350;
  const {job_id:id}=await f.ask("restart-bridge");
  const job=await f.pending(id);
  assert.equal(job.pending_confirm.url,"");
  assert.equal(f.calls.length,0);
  await f.finished(id,"failed");
  assert.equal(f.calls.length,0);
});
it("aynı konuşmanın eşzamanlı iki turu birbirini onaylamaz",async t=>{
  const f=await fixture(t);
  const a=await f.ask("restart-backend","codex");
  const p=await f.pending(a.job_id);
  const ownerA=f.owner();
  const b=await f.ask("restart-backend","claude");
  const q=await f.pending(b.job_id);
  const ownerB=f.owner();
  await f.decide(p.pending_confirm.url);
  await f.decide(ownerB);
  assert.equal(f.calls.length,0);
  await f.decide(ownerA);
  await f.finished(a.job_id);
  assert.equal(f.calls.length,1);
  await f.decide(q.pending_confirm.url,"reject");
  await f.finished(b.job_id,"failed");
  assert.equal(f.calls.length,1);
});
it("durum yeniden kontrol edilirken iptal edilen iş geçerli onayla bile başlamaz",async t=>{
  const f=await fixture(t);
  let release;
  const wait=new Promise(resolve=>{release=resolve;});
  let entered;
  const started=new Promise(resolve=>{entered=resolve;});
  const invoke=f.deps.runner.operations.run;
  f.deps.runner.operations.run=async (file,args,opts)=>{
    if(args.at(-1)==="--local"){entered();await wait;}
    return invoke(file,args,opts);
  };
  const {job_id:id}=await f.ask("restart-bridge");
  await f.pending(id);
  await f.decide(f.owner());
  await started;
  await f.call("/jobs/"+id+"/cancel",{});
  release();
  await f.finished(id,"cancelled");
  assert.equal(f.calls.length,0);
});
