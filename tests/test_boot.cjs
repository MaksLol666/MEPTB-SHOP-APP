const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const html = fs.readFileSync("webapp/index.html", "utf8");
const start = html.indexOf("async function loadData(render,onReady)");
const end = html.indexOf('document.querySelectorAll("[data-nav]").forEach(b=>b.onclick', start);
assert.ok(start > 0 && end > start);
assert.ok(html.includes('id="bootSplash"') && html.includes('id="app" inert aria-hidden="true"'));
function element() {
  const values = new Set(), attrs = new Map();
  return { hidden:false, textContent:"", classList:{add:k=>values.add(k),remove:k=>values.delete(k),contains:k=>values.has(k)},
    setAttribute:(k,v)=>attrs.set(k,v),removeAttribute:k=>attrs.delete(k),hasAttribute:k=>attrs.has(k) };
}
(async () => {
  const elements = Object.fromEntries(["bootSplash","bootProgress","bootErrorPanel","bootError","retryBoot","app"].map(id=>[id,element()]));
  const body = element(), meta = {};
  let rendered = 0, mode = "sdk-error", releaseFavorites;
  const sdk = {initData:"signed-test",ready(){},expand(){},setHeaderColor(){},setBackgroundColor(){}};
  const ctx = vm.createContext({
    document:{body,getElementById:id=>elements[id],querySelector:()=>meta},
    tg:null,booting:false,data:null,cart:{},cartQuantityDraft:{},favoriteIds:new Set(),view:"home",
    setContent(){},updateShopStatus(){},updateNav(){},renderHome(){rendered++},
    loadTelegramSDK:async()=>{if(mode==="sdk-error")throw Error("SDK недоступен");return sdk},
    shopJSON:async path=>{
      if(path==="/api/catalog"){if(mode==="server-error")throw Error("Сервер недоступен");return {catalogs:[],pricing:{}}}
      if(path==="/api/cart")return {items:[]};
      if(path==="/api/favorites")return new Promise(resolve=>{releaseFavorites=resolve});
    },
    setTimeout
  });
  vm.runInContext(html.slice(start,end),ctx);
  await ctx.boot();
  assert.equal(elements.bootError.textContent,"SDK недоступен");
  assert.equal(elements.bootErrorPanel.hidden,false);
  assert.equal(elements.bootProgress.hidden,true);
  assert.equal(elements.app.hasAttribute("inert"),true);
  mode="server-error";
  await elements.retryBoot.onclick();
  assert.equal(elements.bootError.textContent,"Сервер недоступен");
  assert.equal(elements.bootSplash.hidden,false);
  mode="ok";
  const pending=elements.retryBoot.onclick();
  await new Promise(resolve=>setTimeout(resolve,200));
  assert.equal(rendered,1);
  assert.equal(elements.bootSplash.hidden,true);
  assert.equal(elements.app.hasAttribute("inert"),false);
  assert.equal(elements.app.hasAttribute("aria-hidden"),false);
  assert.equal(typeof releaseFavorites,"function");
  releaseFavorites({items:[]});await pending;
  assert.equal(ctx.booting,false);
  console.log("Boot splash: SDK failure, server failure, retry, successful reveal, nonblocking favorites — passed.");
})().catch(err=>{console.error(err);process.exitCode=1});
