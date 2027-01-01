"use strict";

// Apply the saved palette before the browser paints the dashboard.
const themeKey = "agentrelay.theme";
const systemDark = matchMedia("(prefers-color-scheme: dark)");
let theme = "system";
try {
  const saved = localStorage.getItem(themeKey);
  if (saved === "light" || saved === "dark") theme = saved;
} catch { /* Storage is optional in private browsers. */ }

function applyTheme() {
  document.documentElement.dataset.theme =
    theme === "system" ? (systemDark.matches ? "dark" : "light") : theme;
}
applyTheme();
systemDark.addEventListener("change", applyTheme);

const $ = id => document.getElementById(id);
const fmt = n => (n ?? 0).toLocaleString("en-US");
const pct = (n, d) => d ? +(100*n/d).toFixed(1) + "%" : "N/A";
const money = n => new Intl.NumberFormat("en-US", {
  style:"currency", currency:"USD", maximumFractionDigits:4
}).format(n/1e6);
const rate = m => pct(m.succeeded || 0, (m.succeeded || 0) + (m.failed || 0));
const byJobs = (a,b) => (b.jobs || 0) - (a.jobs || 0);
let data, active = "workspaces", loading;

function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (cls) node.className = cls;
  return node;
}
function svg(tag, attrs, parent) {
  const node = document.createElementNS("http://www.w3.org/2000/svg",tag);
  for (const [k,v] of Object.entries(attrs)) node.setAttribute(k,v);
  parent.append(node);
  return node;
}

function overview(m) {
  const metrics = [
    ["Total jobs", fmt(m.jobs),fmt(m.work)+" work · "+fmt(m.test)+" tests", "M3 7l9-4 9 4-9 4z M3 12l9 4 9-4 M3 17l9 4 9-4"],
    ["Success rate",rate(m),fmt(m.succeeded)+" successful","M21 12a9 9 0 1 1-9-9 9 9 0 0 1 9 9 M8 12l3 3 5-6"],
    ["Failed jobs",fmt(m.failed),fmt((m.cancelled||0)+(m.interrupted||0))+" cancelled or interrupted","M12 3 2 21h20Z M12 10v4m0 3v.1"],
    ["Running",fmt(m.running),fmt(m.queued)+" queued","M2 12h5l3-9 4 18 3-9h5"]
  ];
  $("summary").replaceChildren(...metrics.map(([label,value,detail,d])=>{
    const box=el("div",null,"stat"), title=el("div",null,"stat-label");
    svg("path",{d},svg("svg",{viewBox:"0 0 24 24","aria-hidden":"true"},title));
    title.append(label);
    box.append(title,el("strong",value),el("small",detail));
    return box;
  }));
  const done=m.succeeded+m.failed;
  const stages=[
    ["Retrieval",m.retrieved,m.retrievals],
    ["Inference",m.inferred,m.inference_jobs],
    ["Verified answers",m.verified,m.checked]
  ];
  $("stages").replaceChildren(...stages.map(([label,n,d])=>{
    const item=el("div");
    item.append(el("small",label),el("strong",pct(n||0,d)),el("small",fmt(n)+" / "+fmt(d)));
    return item;
  }));
  const targets=[
    ["First attempt",m.first,done,95],
    ["Eventual",m.succeeded,done,99],
    ["Timeouts",m.timeouts,done,-2],
    ["Aligned pins",m.aligned,(m.aligned||0)+(m.different||0)+Math.max(0,done-(m.pinned||0)),-10],
    ["Evidence enforced",m.enforced,m.mandatory,100]
  ];
  $("targets").replaceChildren(...targets.map(([label,n,d,goal])=>{
    const value=100*(n||0)/d, passed=goal<0?value< -goal:value>=goal;
    const item=el("div"), indicator=el("strong",pct(n||0,d),!d?"":passed?"pass":"miss");
    item.title=fmt(n)+" of "+fmt(d);
    item.append(el("small",label),indicator,el("small",(goal<0?"< ":"≥ ")+Math.abs(goal)+"%"));
    return item;
  }));
  const breakdown = [
    ["Recovered jobs",fmt(m.recovered)],["Evidence retrieved",pct(m.evidenced||0,m.mandatory)],
    ["Delegation rate",pct(m.work||0,(m.work||0)+(m.skips||0))],
    ["Reported skips",fmt(m.skips)],["Unclassified jobs",fmt(m.unknown)],
    ["Tokens reported",m.tokens || m.known ? fmt(m.tokens) : "N/A"],
    ["Est. cost · "+fmt(m.priced)+" jobs",m.priced ? money(m.cost) : "N/A"],
    ["Est. savings · "+fmt(m.compared)+" jobs",m.compared ? money(m.savings) : "N/A"]
  ];
  $("accounting").replaceChildren(...breakdown.map(([label,value])=>{
    const cell=el("div");
    cell.append(el("small",label),el("strong",value));
    return cell;
  }));
}

function draw() {
  if (!data) return;
  const box=$("chart"), w=box.clientWidth, h=box.clientHeight;
  const series=data.series, last=series.length-1, left=42, right=w-13, bottom=h-29;
  box.replaceChildren();
  if (!data.total.jobs) {
    box.append(el("p","No submissions in this view. Try a wider time range.","empty"));
    return;
  }
  const plot=svg("svg",{viewBox:"0 0 "+w+" "+h,role:"img","aria-label":"Successful and failed jobs over time, UTC"},box);
  const grad=svg("linearGradient",{id:"fade",x1:0,x2:0,y1:0,y2:1},svg("defs",{},plot));
  for (const [offset,opacity] of [[0,.22],[1,.015]]) {
    svg("stop",{offset,"stop-color":"var(--blue)","stop-opacity":opacity},grad);
  }
  const max=Math.max(1,...series.flatMap(m=>[m.succeeded||0,m.failed||0]));
  const step=Math.ceil(max/4), x=i=>left+(right-left)*i/last, y=n=>bottom-(n||0)*(bottom-14)/(4*step);
  for (let i=0;i<=4;i++) {
    const pos=y(i*step);
    svg("line",{x1:left,x2:right,y1:pos,y2:pos,stroke:"var(--line)","stroke-dasharray":i?"4 4":"none"},plot);
    svg("text",{x:left-9,y:pos+4,"text-anchor":"end"},plot).textContent=fmt(i*step);
  }
  const stamps=series.map((m,i)=>new Date((data.at-(last-i)*data.step)*1000));
  const labels=Math.min(last, w<470?3:6);
  for (let n=0;n<=labels;n++) {
    const i=Math.round(last*n/labels), t=stamps[i];
    svg("text",{x:x(i),y:h-4,"text-anchor":n===labels?"end":n?"middle":"start"},plot).textContent=
      data.step===3600 ? t.toISOString().slice(11,16) : t.toLocaleDateString("en-US",{month:"short",day:"numeric",timeZone:"UTC"});
  }
  for (const [field,color] of [["succeeded","var(--blue)"],["failed","var(--red)"]]) {
    const points=series.map((m,i)=>x(i)+","+y(m[field])).join(" ");
    if (field==="succeeded") svg("polygon",{points:left+","+bottom+" "+points+" "+right+","+bottom,fill:"url(#fade)"},plot);
    svg("polyline",{points,stroke:color,fill:"none","stroke-width":field==="failed"?2:3,"stroke-linejoin":"round"},plot);
    series.forEach((m,i)=>{
      const point=svg("circle",{cx:x(i),cy:y(m[field]),r:last<10?4.6:3,stroke:"var(--surface)","stroke-width":1.6,fill:color},plot);
      svg("title",{},point).textContent="Until "+stamps[i].toUTCString()+" · "+fmt(m[field])+" "+field;
    });
  }
}

function bars() {
  const models=data.models.slice().sort(byJobs).slice(0,5);
  $("bars").replaceChildren(...models.map(m=>{
    const bar=el("div"), line=el("div",null,"row"), meter=el("progress");
    line.append(el("span",m.name),el("strong",fmt(m.jobs)));
    meter.max=models[0].jobs;
    meter.value=m.jobs;
    meter.setAttribute("aria-label",m.name+" jobs relative to busiest model");
    bar.title=m.endpoint+" / "+m.name;
    bar.append(line,meter);
    return bar;
  }));
  if (!models.length) $("bars").append(el("p","No assigned models.","empty"));
}

function spark(counts) {
  const box=el("span",null,"spark"), max=Math.max(1,...counts);
  const plot=svg("svg",{viewBox:"0 0 108 24",role:"img","aria-label":counts.join(", ")},box);
  counts.forEach((v,i)=>{
    const step=108/counts.length,h=22*v/max;
    const bar=svg("rect",{x:i*step,width:step-1,y:23-h,height:Math.max(h,1),
      rx:1,fill:v?"var(--red)":"var(--control)"},plot);
    svg("title",{},bar).textContent=fmt(v)+" failures";
  });
  return box;
}

const pageSize=50;
let page=0;
function eventTime(at, outcome) {
  if (at==null) return "—";
  const date=new Date(at*1000);
  const stamp=el("time",date.toLocaleString(undefined,{
    month:"short",day:"numeric",hour:"2-digit",minute:"2-digit"
  }));
  stamp.dateTime=stamp.title=date.toISOString();
  if (outcome) stamp.append(el("small",outcome,outcome==="Failed"?"failed":""));
  return stamp;
}

function badges(m) {
  const values=[];
  if (m.public_only) values.push("Public only");
  if (m.local) values.push("Local");
  if (m.billing==="metered") values.push("Metered");
  if (m.billing==="subscription") values.push("Subscription");
  return values;
}

function catalog(view) {
  const query=$("catalog-search").value.toLowerCase().trim().split(/\s+/);
  const matches=data.catalog.filter(m=>{
    if ($("unused").checked && m.jobs) return false;
    const text=[m.provider,m.model,m.endpoint,m.selection,...badges(m),...m.workspaces]
      .join(" ").toLowerCase();
    return query.every(word=>text.includes(word));
  }).sort((a,b)=>a.provider.localeCompare(b.provider) || a.endpoint.localeCompare(b.endpoint)
    || a.model.localeCompare(b.model));
  page=Math.min(page,Math.max(0,Math.ceil(matches.length/pageSize)-1));
  const start=page*pageSize, end=Math.min(matches.length,start+pageSize);
  $("matches").textContent=matches.length ? (start+1)+"–"+end+" of "+fmt(matches.length) : "0 results";
  $("previous").hidden=$("next").hidden=matches.length<=pageSize;
  $("previous").disabled=!page;
  $("next").disabled=end>=matches.length;
  if (!matches.length) {
    view.replaceChildren(el("p","No models match these filters.","empty"));
    return;
  }
  const grid=el("table",null,"catalog"), head=grid.createTHead().insertRow();
  for (const name of ["Model / endpoint","Access & billing","Jobs","Last work inference","Last test","Catalog check"]) {
    head.append(el("th",name));
  }
  const labels={succeeded:"Reachable",failed:"Failed",partial:"Partial"};
  let provider,body;
  for (const m of matches.slice(start,end)) {
    if (provider!==m.provider) {
      provider=m.provider;
      body=grid.createTBody();
      const title=el("th",provider,"provider");
      title.scope="rowgroup";
      title.colSpan=6;
      body.insertRow().append(title);
    }
    const row=body.insertRow(), model=row.insertCell(), tags=row.insertCell();
    model.append(m.model,el("small",m.endpoint));
    model.title=m.workspaces.join(", ") || "No workspace grant";
    for (const label of badges(m)) tags.append(el("span",label,"badge "+label.split(" ")[0]));
    tags.append(el("small",m.require_model_pin?"Pin endpoint + model":
      m.selection==="explicit"?"Pin endpoint":m.selection==="overflow"?"Overflow":"Automatic"));
    row.insertCell().append(m.jobs?fmt(m.jobs):el("small","Unused"));
    row.insertCell().append(eventTime(m.inferred_at));
    row.insertCell().append(eventTime(m.tested_at,m.test_passed?"Passed":"Failed"));
    row.insertCell().append(eventTime(m.checked_at,labels[m.check_outcome]));
  }
  view.replaceChildren(grid);
}

function table() {
  if (!data) return;
  const rows=[], view=$("table");
  let headers;
  const summary=$("skill-summary");
  summary.hidden=active!=="skills";
  $("catalog-controls").hidden=active!=="catalog";
  if (active==="catalog") return catalog(view);
  if (active==="skills") {
    const {counts:c,groups}=data.skills;
    const cards=[
      ["Skill adoption",pct(c.skilled||0,c.routed),fmt(c.skilled)+" of "+fmt(c.routed)+" routed"],
      ["Skill success",pct(c.successful||0,c.skilled),fmt(c.successful)+" successful"],
      ["Avg. added tokens",c.skilled?fmt(Math.round(c.tokens/c.skilled)):"N/A","Estimated per job"],
      ["Quality comparisons",fmt(c.pairs),"Matched test pairs"]
    ];
    summary.replaceChildren(...cards.map(([label,value,note])=>{
      const card=el("div");
      card.append(el("small",label),el("strong",value),el("small",note));
      return card;
    }));
    headers=["Skill and version","Workspace","Model","Jobs","Success","Added tokens","Pairs","Quality / 100"];
    for(const g of groups) {
      const label=el("span",Object.keys(g.versions).join(" + "));
      label.append(el("small",g.variant+" · "+Object.values(g.versions).map(s=>s.slice(0,8)).join(" + ")));
      const scope=el("span",g.workspace+" / "+g.profile);
      scope.append(el("small",g.purpose+" · "+g.mode));
      const model=el("span",g.model);
      model.append(el("small",g.endpoint));
      const quality=el("span",g.pairs?g.baseline_score+" → "+g.skill_score:"Unrated");
      if(g.pairs) quality.append(el("small","Baseline → skilled"));
      rows.push([label,scope,model,fmt(g.jobs),el("span",pct(g.succeeded,g.jobs),
        "rate"+(g.succeeded<g.jobs?" low":"")),fmt(g.average_tokens),fmt(g.pairs),quality]);
    }
  }
  if (active==="workspaces" || active==="models") {
    const models=active==="models";
    headers=[models?"Model":"Workspace","Jobs","Successful","Failed","Success rate","Running","Queued","Avg. run","Tokens"];
    if (!models) headers.push("Retrieval","Inference","Verified answers");
    for (const m of (models?data.models:data.spaces).slice().sort(byJobs)) {
      const title=el("span",m.name);
      if (models) title.append(el("small",m.endpoint));
      const badge=rate(m)==="N/A"?"N/A":el("span",rate(m),"rate"+(m.failed?" low":""));
      rows.push([title,fmt(m.jobs),fmt(m.succeeded),el("span",fmt(m.failed),m.failed?"failed":""),badge,
        fmt(m.running),fmt(m.queued),m.timed?(m.seconds/m.timed).toFixed(1)+"s":"N/A",m.tokens||m.known?fmt(m.tokens):"N/A"]);
      if (!models) rows.at(-1).push(pct(m.retrieved||0,m.retrievals),
        pct(m.inferred||0,m.inference_jobs),pct(m.verified||0,m.checked));
    }
  } else if (active==="errors") {
    headers=["Cause","Workspace","Model","Task","Failures","Share","Trend · UTC"];
    for (const m of data.failures.slice().sort((a,b)=>b.count-a.count)) {
      const cause=el("span",m.cause.replaceAll("_"," "));
      cause.append(el("small",m.endpoint||"Before dispatch"));
      rows.push([cause,m.workspace,m.model||"Unassigned",m.task,fmt(m.count),
        pct(m.count,data.total.failed),spark(m.trend)]);
    }
  } else if (active==="tools") {
    headers=["Tool","Workspace","Calls","Nonempty","Empty","Success","Avg. latency","Latest result","Work pause","Issues"];
    for (const m of data.tools) {
      rows.push([m.tool,m.workspace,fmt(m.calls),fmt(m.succeeded),fmt(m.issues.empty),pct(m.succeeded,m.calls),
        m.average_ms==null?"N/A":fmt(m.average_ms)+" ms",
        !m.calls?"No calls":m.latest_issue||"Success",
        m.circuit_open_until?"Circuit open until "+new Date(m.circuit_open_until*1000).toLocaleTimeString():
          m.empty_pause_until?"Empty until "+new Date(m.empty_pause_until*1000).toLocaleTimeString():"None",
        Object.entries(m.issues).map(([k,n])=>k.replaceAll("_"," ")+" × "+n).join(", ")||"None"]);
    }
  }
  if (active==="queue") {
    headers=["Workspace","Status","Endpoint","Model","Jobs","Oldest wait","Observed constraint"];
    for (const m of data.live) if (m.status==="running") rows.push([m.workspace,m.status,m.endpoint||"Pending",m.model||"Pending",fmt(m.count),"—","—"]);
    for (const m of data.queue_details) rows.push([m.workspace,"queued",m.endpoint||"Automatic",m.model||"Automatic",fmt(m.count),fmt(m.oldest_s)+"s",m.reason.replaceAll("_"," ")]);
  }
  if (active==="reliability") {
    headers=["Model","Endpoint","Attempt success","Failures","Timed calls","P50","P95","P99"];
    for (const m of data.inference) rows.push([m.model,m.endpoint,rate(m),fmt(m.failed),fmt(m.samples),
      ...[m.p50,m.p95,m.p99].map(n=>n==null?"N/A":fmt(n)+" ms")]);
  }
  if (active==="first") {
    headers=["Original model","Endpoint","Profile","Workspace","Work jobs","First success","First failures","Recovered","Eventual"];
    for (const m of data.first_attempts.slice().sort(byJobs)) rows.push([m.model,m.endpoint,m.profile||"No profile",
      m.workspace,fmt(m.jobs),pct(m.first,m.jobs),fmt(m.jobs-m.first),fmt(m.recovered),pct(m.succeeded,m.jobs)]);
  }
  if (active==="capacity") {
    headers=["Model","Endpoint","Workspace","Selection","Last hour","Free slots","GPU lease","GPU placement","Broker health","Queued","Est. wait","Resident run · 30d","Unleased run · 30d"];
    for (const m of data.capacity) rows.push([m.model,m.endpoint,m.workspace,m.selection,
      m.age_s==null?"Unknown":m.latest+" · "+fmt(m.age_s)+"s ago",fmt(m.available),
      m.admission,m.gpu_placement||"Unmanaged",Object.entries(m.brokers||{}).map(([k,v])=>k+" · "+v).join(", ")||"Off",
      fmt(m.queued),m.wait==null?"N/A":fmt(m.wait)+"s",
      ...[m.resident,m.unleased].map(v=>v==null?"N/A":v[1]+"s ("+fmt(v[0])+")")]);
  }
  if (["routing","clients","tasks"].includes(active)) {
    headers=[active==="routing"?"Selection":active==="clients"?"Client":"Task","Finished","First attempt","Eventual",
      "Recovered","Pinned","Aligned","Different"];
    const list=active==="routing"?data.routing:active==="clients"?data.callers:data.tasks;
    for (const m of list.slice().sort(byJobs)) rows.push([m.name.replaceAll("_"," "),fmt(m.jobs),
      pct(m.first,m.jobs),rate(m),fmt(m.recovered),fmt(m.pinned),fmt(m.aligned),fmt(m.different)]);
  }
  if (active==="retries") {
    headers=["First attempt","Cause","Retry route","Retried","Recovered","Success"];
    for (const m of data.retries) rows.push([m.source+" / "+m.source_model,m.cause.replaceAll("_"," "),
      m.endpoint+" / "+m.model,fmt(m.jobs),fmt(m.recovered),rate(m)]);
  }
  if (active==="skips") {
    const labels={codex:"Codex",opencode:"OpenCode",hermes:"Hermes",other:"Other",unclassified:"Unclassified"};
    const entries=Object.entries(data.skip_breakdown);
    const present=new Set(entries.flatMap(([,counts])=>Object.keys(counts)));
    const callers=Object.keys(labels).filter(key=>present.has(key));
    callers.push(...Array.from(present).filter(key=>!Object.hasOwn(labels,key)).sort());
    const count=counts=>Object.values(counts).reduce((sum,n)=>sum+n,0);
    headers=["Skip reason",...callers.map(key=>Object.hasOwn(labels,key)?labels[key]:key),"Total","Share"];
    for (const [reason,counts] of entries.sort((a,b)=>count(b[1])-count(a[1])||a[0].localeCompare(b[0]))) {
      const reasons={
        pin_unavailable:"Pinned model unavailable",capacity_busy:"All eligible routes busy",
        capability_missing:"Missing capability",connectivity_failure:"Connection failed"
      };
      const title=reasons[reason]||reason.replaceAll("_"," ");
      rows.push([title[0].toUpperCase()+title.slice(1),...callers.map(key=>fmt(counts[key])),
        fmt(count(counts)),pct(count(counts),data.total.skips)]);
    }
    if (entries.length) {
      rows.push([el("strong","All skips"),...callers.map(key=>
        fmt(entries.reduce((sum,[,counts])=>sum+(counts[key]||0),0))),fmt(data.total.skips),"100%"]);
    } else {
      const work=["work","all"].includes($("purpose").value);
      view.replaceChildren(el("p",work?"No skips reported in this view.":"Skips appear under All jobs or Work only.","empty"));
      return;
    }
  }
  const grid=el("table"), head=grid.createTHead().insertRow(), body=grid.createTBody();
  for (const name of headers) head.append(el("th",name));
  for (const items of rows) {
    const row=body.insertRow();
    for (const item of items) row.insertCell().append(item);
  }
  const empty={
    skills:"No completed skill jobs in this view. Try Tests only for comparisons.",
    workspaces:"No configured workspaces.", models:"No assigned models.",
    errors:"No failed jobs in this view.", tools:"No delegated tools configured.",
    first:"No finished work with inference. Select Work or All jobs.",
    queue:"No active jobs."
  };
  view.replaceChildren(rows.length?grid:el("p",empty[active]||"No observations in this view.","empty"));
}

async function refresh() {
  loading?.abort();
  const controller=loading=new AbortController();
  const q=new URLSearchParams(["workspace","days","purpose"].map(id=>[id,$(id).value]));
  try {
    const response=await fetch("/metrics?"+q,{signal:controller.signal});
    if (!response.ok) throw Error();
    const next=await response.json();
    if (controller!==loading) return;
    data=next;
    const select=$("workspace");
    if (select.length===1) for (const w of data.workspaces) select.add(new Option(w,w));
    $("error").hidden=true;
    $("view").hidden=false;
    $("updated").parentElement.classList.remove("offline");
    $("updated").textContent="Updated "+new Date(data.at*1000).toLocaleTimeString([], {hour:"2-digit",minute:"2-digit"});
    const {configured,limit}=data.endpoints;
    $("endpoint-meter").max=limit;
    $("endpoint-meter").value=configured;
    $("endpoint-count").textContent=fmt(configured)+" / "+fmt(limit)+" used · "+fmt(limit-configured)+" free";
    overview(data.total);
    draw();
    bars();
    table();
  } catch {
    if (controller!==loading) return;
    $("view").hidden=true;
    $("updated").textContent="Disconnected";
    $("updated").parentElement.classList.add("offline");
    $("error").hidden=false;
    $("error").textContent="Metrics unavailable. Check the dashboard database connection and retry.";
  }
}
document.addEventListener("DOMContentLoaded", () => {
  for (const radio of document.querySelectorAll('input[name="theme"]')) {
    radio.checked = radio.value === theme;
    radio.onchange = () => {
      theme = radio.value;
      applyTheme();
      try {
        if (theme === "system") localStorage.removeItem(themeKey);
        else localStorage.setItem(themeKey, theme);
      } catch { /* Keep the selection for this page. */ }
    };
  }
  const tabs = document.querySelectorAll("nav button");
  tabs.forEach(tab=>tab.onclick=()=>{
    active=tab.dataset.view;
    tabs.forEach(t=>t.setAttribute("aria-pressed",String(t===tab)));
    table();
  });
  $("open-catalog").onclick=()=>{
    document.querySelector('[data-view="catalog"]').click();
    $("catalog-search").focus();
    $("catalog-controls").scrollIntoView({block:"center"});
  };
  $("catalog-search").oninput=$("unused").onchange=()=>{page=0; table();};
  $("previous").onclick=()=>{page--; table();};
  $("next").onclick=()=>{page++; table();};
  document.querySelectorAll("select").forEach(s=>s.onchange=()=>{page=0;refresh();});
  $("refresh").onclick=refresh;
  window.addEventListener("resize",draw);
  document.addEventListener("visibilitychange",()=>{if (!document.hidden) refresh();});
  setInterval(()=>{if (!document.hidden) refresh();},30000);
  refresh();
});
