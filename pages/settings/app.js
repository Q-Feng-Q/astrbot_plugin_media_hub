/* 媒体解析中枢。表单和平台列表操作同一份配置草稿。 */
(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const escape = value => String(value ?? "").replace(/[&<>"']/g, c => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  })[c]);
  const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;
  const sections = {
    parsers: ["平台管理", "grid"], message: ["消息设置", "message"], trigger: ["触发与权限", "shield"],
    test: ["解析测试", "test"], system: ["系统设置", "tune"],
  };
  const groups = {
    trigger: ["trigger","permissions","parse_rate_limit"], message: ["message","translation"],
    system: ["admin","download","proxy","media_relay"],
  };
  const commentsPath = "message.hot_comments.overrides";
  const excludedPath = "message.hot_comments.excluded";
  const fieldsPath = "message.text_metadata.fields";
  const picked = new Set();
  let expanded = "", example = "bilibili", scene = "video", dialogType = "", scope = [];
  const channelFor = { bilibili_enhanced: "bilibili", wechat: "wechat", steam: "steam", pixiv: "pixiv" };
  const modePath = "message.packing.mode";
  const thresholdsPath = "message.packing.thresholds";
  const customModePath = "message.packing.platform_modes";
  const fieldIndex = new Map();
  let schema, baseline, draft, providers, revision, platforms;
  let active = "parsers", filter = "all", keyword = "", pending = false;
  let changes = [], preview = false, reloadRequired = false, stale = false;

  function get(obj, path) {
    return path.split(".").reduce((val, key) => val?.[key], obj);
  }
  function set(obj, path, value) {
    const keys = path.split(".");
    const last = keys.pop();
    let dest = obj;
    for (const key of keys) dest = dest[key] ||= {};
    dest[last] = value;
  }
  function indexFields(tree, path = "", parents = []) {
    for (const [key, field] of Object.entries(tree)) {
      if (field.invisible) continue;
      const full = path ? `${path}.${key}` : key;
      const entry = { ...field, path: full, parent: path, parents, root: full.split(".")[0] };
      fieldIndex.set(full, entry);
      if (field.type === "object") indexFields(field.items, full, [...parents, full]);
    }
  }
  function dependency(field) {
    for (const path of [...field.parents, field.path]) {
      const item = fieldIndex.get(path);
      for (const [key, value] of Object.entries(item.condition || {})) {
        const target = item.parent ? `${item.parent}.${key}` : key;
        if (get(draft, target) !== value) return { target, value };
      }
    }
    return null;
  }

  const platformFor = path => channelFor[path.split(".")[0]] ||
    ([customModePath,commentsPath].some(p => path.startsWith(p+".")) ? path.split(".").pop() : "");
  const groupFor = path => {
    const root = path.split(".")[0];
    if (channelFor[root] || path.startsWith(customModePath) || path.startsWith(commentsPath) || path === excludedPath) return "parsers";
    return Object.keys(groups).find(key => groups[key].includes(root)) || root;
  };
  const platform = id => platforms.find(p=>p.id === id);
  const nameOf = id => platform(id)?.name || "未匹配";
  const onPlatforms = () => platforms.filter(p=>enabled(p.id));
  const sectionNames = {
    trigger:"触发方式","message.packing":"发送方式","message.text_metadata":"正文与卡片",
    "message.media_display":"视频、图片与音频","message.hot_comments":"评论",translation:"翻译与 AI 总结",
    admin:"管理与调试",download:"下载与缓存",media_relay:"媒体中转",proxy:"网络代理",
    "message.archive":"ZIP 归档","message.retry":"失败后补发",bilibili_enhanced:"登录与画质","message.reaction":"表情回应","message.opening":"开场语",
  };
  const fieldTitle = f => sectionNames[f.path] || f.description.replace(/^(发送行为|附加内容|导出行为)：/, "");
  function precondition(path) {
    if (path === "admin.debug_chat") return ""; // 临时调试也使用此开关
    const field = fieldIndex.get(path);
    const dep = field && dependency(field);
    if (dep) return dep.target;
    const {message:m,translation:t} = draft;
    if (["message.retry.video","message.retry.image"].includes(path) && !m.retry.minutes) return "message.retry.minutes";
    const on = onPlatforms();
    if (path.startsWith("message.media_display") && !on.some(p=>outputKey("media_platforms",p.id))) return "parsers";
    if (path === "message.media_display.forward_video_limit_mb" &&
        !on.some(p=>p.video && outputKey("media_platforms",p.id) && effectiveMode(p.id)!==modeLabels[0])) return modePath;
    if (/^(message\.(text_metadata|hot_comments)|translation)(\.|$)/.test(path) &&
        !on.some(p=>outputKey("text_platforms",p.id))) return "parsers";
    if (path === "message.media_display.send_douyin_music" && (!enabled("douyin") || !outputKey("media_platforms","douyin"))) return "platform:douyin";
    if (path === "message.media_display.interleave_images" && !m.text_metadata.fields.includes("body")) return fieldsPath;
    if (["message.archive.max_total_size_mb","message.opening.archive_content"].includes(path) && !m.archive.command.trim()) return "message.archive.command";
    if (path === "translation.summary_read_images" && !t.summary_categories.some(k=>k !== "repository")) return "translation.summary_categories";
    const summary = t.summary_categories.length || t.video_summary_enabled;
    if (path === "translation.summary_exclusions" && !summary) return "translation.summary_categories";
    if (path.startsWith("translation.llm") && !summary && !t.enable) return "translation.enable";
    return "";
  }
  const visibleField = path => !precondition(path);
  function renderNav() {
    $("nav").innerHTML = `<div class="nav-group">${Object.entries(sections).map(([key,[name,mark]])=>
      `<button type="button" data-nav="${key}" ${active === key ? 'aria-current="page"' : ""}>
        ${icon(mark,19)}<span>${name}</span></button>`).join("")}</div>`;
  }
  function updateStatus() {
    if (!draft) return;
    changes = [];
    for (const [path,field] of fieldIndex) {
      if (field.type !== "object" && JSON.stringify(get(baseline,path)) !== JSON.stringify(get(draft,path))) changes.push(path);
    }
    const count = changeRows().length;
    const dirty = count > 0;
    $("save").disabled = $("undo").disabled = $("status").disabled = pending || !dirty;
    $("saveLabel").textContent = pending ? "处理中…" : preview ? "保存预览" : "保存并应用";
    $("status").className = dirty || reloadRequired || stale ? "changed" : "";
    $("status").textContent = dirty ? `${count} 项改动 ›` : stale ? "需重新读取" : reloadRequired ? "待重载" : preview ? "离线预览" : "已同步";
    $("reloadNeeded").hidden = !reloadRequired && !stale;
    $("reloadText").textContent = stale ? "配置已在其他页面更新。请重新读取后再测试或保存。" :
      "已保存，待重载。机器人仍使用旧设置，链接测试和环境检查已暂停。" + (dirty ? "请先保存或撤销新改动。" : "");
    $("applyReload").disabled = pending || (!stale && dirty);
    $("applyReload").textContent = stale ? "重新读取配置" : "重试重载";
    if (stale) $("save").disabled = true;
    if ($("runCheck")) $("runCheck").disabled = checking || pending || preview || reloadRequired || stale;
    if ($("runTest")) $("runTest").disabled = !!job || sending || pending || preview || reloadRequired || stale;
    const affected = new Set(changes.map(groupFor));
    document.querySelectorAll("[data-nav]").forEach(el=>el.classList.toggle("modified",affected.has(el.dataset.nav)));
    document.querySelectorAll("[data-field]").forEach(el=>el.classList.toggle("modified",changes.includes(el.dataset.field)));
    $("total").textContent = active==="parsers" ? `已开启 ${onPlatforms().length} / ${platforms.length}` : "";
    if ($("draftTip")) $("draftTip").hidden = !dirty;
    if ($("quickDebug")) {
      $("quickDebug").checked = draft.admin.debug;
      $("quickDebug").disabled = pending;
      $("quickHint").textContent = changes.includes("admin.debug") ? "保存后生效" : debug.permanent ? "已常驻开启" : "常驻调试";
    }
    refreshPreview();
  }
  function action(target, title="查看设置") {
    return target ? `<button class="link" type="button" data-jump="${escape(target)}">${title}${icon("right",14)}</button>` : "";
  }
  function notice(text="", kind="info", target="", label) {
    $("notice").hidden = !text;
    $("notice").className = "notice "+kind;
    $("notice").innerHTML = text ? `${icon(kind==="success"?"check":"info")}<span>${escape(text)}</span>
      ${action(target,label)}<button class="icon-button" data-dismiss aria-label="关闭提示">${icon("close",16)}</button>` : "";
  }
  function sheet(type,title,content,buttons="") {
    dialogType = type;
    $("sheet").dataset.type = type;
    $("sheetTitle").textContent = title;
    $("sheetContent").innerHTML = content;
    $("sheetActions").innerHTML = buttons;
    if (!$("sheet").open) $("sheet").showModal();
  }
  function closeSheet() {
    $("sheet").close();
    dialogType = "";
  }
  function confirmAction(title, text, label) {
    const dialog = $("confirm");
    $("confirmTitle").textContent = title;
    $("confirmText").textContent = text;
    $("confirmOk").textContent = label;
    dialog.returnValue = "";
    return new Promise(resolve => {
      dialog.addEventListener("close", () => resolve(dialog.returnValue === "ok"), { once: true });
      dialog.showModal();
    });
  }
  function toggle(id, enabled, label, attr) {
    return `<label class="switch"><input type="checkbox" role="switch" id="${escape(id)}" ${attr}
      aria-label="${escape(label)}" ${enabled ? "checked" : ""}><span></span></label>`;
  }
  function options(values, labels, selected) {
    return values.map((v, i) => `<option value="${escape(v)}" ${v === selected ? "selected" : ""}>${escape(labels?.[i] ?? v)}</option>`).join("");
  }
  function choice(values, labels, selected, attributes) {
    return `<div class="select"><select ${attributes}>${options(values, labels, selected)}</select>${icon("down", 15)}</div>`;
  }
  function numeric(field) {
    const { min, max, step } = field.slider || field;
    return `<input type="number" id="${field.path}" data-key="${field.path}" value="${escape(get(draft, field.path))}"
      aria-label="${escape(field.description)}" min="${min ?? 0}" ${max != null ? `max="${max}"` : ""}
      step="${step ?? (field.type === "int" ? 1 : "any")}" required>`;
  }

  // 平台开关独立于输出内容。暂停不删除原来的文字和媒体偏好。
  const outputLabels = { both: "文本和媒体", text: "仅文本", media: "仅媒体", video: "视频直发，帖子图文" };
  const modeIcons = ["single", "merge", "auto"];
  const modeDescriptions = ["正文、评论、媒体依次发", "将结果放进一条转发消息", "达到指定数量再合并"];
  const modeLabels = ["逐条发送", "合并转发", "按条件合并"];
  const platformIcons = {
    bilibili: ["#fb7299", "tv"], douyin: ["#202238", "music"], kuaishou: ["#ff6428", "camera"],
    acfun: ["#f34a61", "A"], hongguo: ["#fa5240", "play"], netease: ["#ea304c", "music"],
    ximalaya: ["#f4773d", "音"], weibo: ["#fb9b23", "微"], xiaohongshu: ["#fa284c", "书"],
    wechat: ["#19b663", "chat"], zhihu: ["#2279fb", "知"], youtube: ["#ed3034", "play"],
    github: ["#242938", "GH"], steam: ["#205483", "game"], pixiv: ["#169bf8", "P"],
    twitter: ["#21242a", "X"], tiktok: ["#262a3b", "music"], gitlab: ["#fa794a", "GL"],
  };
  const outputKey = (key, id) => (draft.parsers[key] || []).includes(id);
  function outputOf(id) {
    const text = outputKey("text_platforms", id);
    const media = outputKey("media_platforms", id);
    if (text && media) return outputKey("video_without_text", id) ? "video" : "both";
    return text ? "text" : media ? "media" : "";
  }
  function enabled(id) {
    return !outputKey("disabled_platforms", id) && !!outputOf(id);
  }
  function setMembership(key, id, value) {
    const selected = new Set(draft.parsers[key]);
    value ? selected.add(id) : selected.delete(id);
    const list = fieldIndex.get("parsers." + key).options;
    const original = baseline.parsers[key] || [];
    // 配置中已有的顺序不会因为一次开关操作而成为未保存的修改。
    draft.parsers[key] = [...new Set([...original, ...list])].filter(k => selected.has(k));
  }
  function setOutput(id, mode) {
    setMembership("text_platforms", id, mode !== "media");
    setMembership("media_platforms", id, mode !== "text");
    setMembership("video_without_text", id, mode === "video");
  }
  function setEnabled(id, on) {
    // 旧版通过同时取消文本和富媒体来关闭平台。
    if (on && !outputOf(id)) setOutput(id, "both");
    setMembership("disabled_platforms", id, !on);
  }
  function modeOf(id) {
    return get(draft, `${customModePath}.${id}`) || "跟随全局";
  }
  function globalMode() {
    return fieldIndex.get(modePath).options.indexOf(get(draft, modePath));
  }
  function logo(item) {
    const palette = ["#3577dc", "#6856bb", "#0c997c", "#2b83a3", "#c57a17", "#4364ad"];
    const [color, mark] = platformIcons[item.id] || [palette[item.index % palette.length], item.name[0]];
    return `<span aria-hidden="true" class="platform-logo" style="--logo:${color}">${symbols[mark] ? icon(mark, 21) : escape(mark)}</span>`;
  }

  const presets = {
    full:["完整解析","正文、媒体文件与可用热评，保留更高条数"],
    brief:["精简解析","标题、作者、原链接和媒体，不发热评"],
    media:["纯媒体","只发视频、图片或音频，缺少媒体时可能无输出"],
    text:["仅文本","保留文字和热评设置，停止下载作品媒体"],
    custom:["自定义","可按平台单独设置，或编辑全局显示内容"],
  };
  function commentCount(id) {
    const hot = draft.message.hot_comments;
    return platform(id).comments && hot.count > 0 && !hot.excluded.includes(id) && outputKey("text_platforms",id)
      ? hot.overrides[id] || hot.count : 0;
  }
  function setComments(id,on) {
    const hot = draft.message.hot_comments;
    const selected = new Set(hot.excluded);
    on ? selected.delete(id) : selected.add(id);
    hot.excluded = [...new Set([...get(baseline,excludedPath),...fieldIndex.get(excludedPath).options])].filter(k=>selected.has(k));
  }
  function presetOf() {
    const on = onPlatforms();
    const {text_metadata:text, media_display:media, hot_comments:hot} = draft.message;
    if (!on.length) return "custom";
    for (const mode of ["media","text"]) if (on.every(p=>outputOf(p.id)===mode)) return mode;
    if (!on.every(p=>outputOf(p.id)==="both")) return "custom";
    const comments = on.filter(p=>p.comments);
    if (text.fields.length===fieldIndex.get(fieldsPath).options.length && text.share_cover &&
        !media.video_cover_only && media.video_send_mode==="文件" && media.audio_send_mode==="文件" &&
        media.interleave_images && media.send_douyin_music && hot.count>=5 &&
        comments.every(p=>commentCount(p.id)>=5)) return "full";
    if (text.fields.length===3 && ["title","author","original_link"].every(k=>text.fields.includes(k))
        && comments.every(p=>!commentCount(p.id))) return "brief";
    return "custom";
  }
  function presetBar() {
    const current = presetOf(), on = onPlatforms().length;
    return `<div class="card preset-bar" id="presets">
      <div class="preset-line"><h2>解析方案</h2>
        <div class="default-mode"><label for="defaultMode">默认发送</label>
        ${choice(fieldIndex.get(modePath).options,modeLabels,get(draft,modePath),'id="defaultMode"')}</div></div>
      <div class="presets">${Object.entries(presets).map(([key,[label,hint]]) =>
        `<button type="button" data-preset="${key}" aria-pressed="${key===current}" title="${hint}" ${!on && key!=="custom" ? "disabled" : ""}>${label}</button>`).join("")}</div>
      <div class="preset-hint"><span>${on ? presets[current][1] : "请先开启需要解析的平台"}</span>
        ${action(globalMode()===2 ? thresholdsPath : "message",globalMode()===2 ? "合并条件" : "消息设置")}</div>
    </div>`;
  }
  function applyProfile(id) {
    if (id==="custom") {
      sheet("custom","自定义解析",`<p>输出内容仅应用至当前开启的 ${onPlatforms().length} 个平台，各平台的发送方式保持不变。</p>
        <label>输出内容${choice(["","both","text","media"],["保持各平台设置",outputLabels.both,outputLabels.text,outputLabels.media],"",'id="customOutput"')}</label>
        <label>全局热评条数<input id="customCount" type="number" min="0" required value="${escape(draft.message.hot_comments.count)}"></label>
        <strong>消息显示内容</strong><div class="chip-set">${fieldIndex.get(fieldsPath).options.map((key,i)=>
          `<label class="chip"><input data-custom-field type="checkbox" value="${key}" ${get(draft,fieldsPath).includes(key)?"checked":""}><span>${icon("check",14)}${fieldIndex.get(fieldsPath).labels[i]}</span></label>`).join("")}</div>`,
        '<button class="button" data-close>取消</button><button class="button primary" id="customApply">应用到草稿</button>');
      return;
    }
    const on = onPlatforms();
    const {media_display:media,text_metadata:text,hot_comments:hot} = draft.message;
    for (const p of on) {
      setOutput(p.id,["text","media"].includes(id)?id:"both");
      if (p.comments && ["brief","full"].includes(id)) setComments(p.id,id==="full");
      if (id==="full" && p.comments && hot.overrides[p.id]>0 && hot.overrides[p.id]<5) hot.overrides[p.id] = 0;
    }
    if (id==="full") {
      text.fields = [...fieldIndex.get(fieldsPath).options];
      text.share_cover = true;
      hot.count = Math.max(Number(hot.count)||0,5);
      Object.assign(media,{video_cover_only:false,video_send_mode:"文件",audio_send_mode:"文件",interleave_images:true,send_douyin_music:true});
    }
    if (id==="brief") text.fields = ["title","author","original_link"];
    if (id==="text" && !text.fields.length) text.fields = [...fieldIndex.get(fieldsPath).options];
    if (id==="media") media.video_cover_only = false;
    renderView();
    notice(`已为 ${on.length} 个开启的平台选择「${presets[id][0]}」，发送方式保持不变。`,"success");
  }
  function applyCustom() {
    const input = $("customCount");
    if (!input.reportValidity() || !Number.isSafeInteger(input.valueAsNumber)) return;
    const output = $("customOutput").value;
    if (output) for (const {id} of onPlatforms()) setOutput(id,output);
    draft.message.hot_comments.count = input.valueAsNumber;
    set(draft,fieldsPath,Array.from($("sheet").querySelectorAll("[data-custom-field]:checked"),el=>el.value));
    closeSheet();
    renderView();
  }

  const filters = {all:"全部平台",favorite:"已收藏",on:"已开启",off:"已关闭",custom:"独立发送"};
  const favorited = id => outputKey("favorites",id);
  function matchedPlatforms() {
    return platforms.filter(({search,id})=>search.includes(keyword.trim().toLowerCase()) &&
      (filter==="all" || filter==="favorite" && favorited(id) || filter==="on" && enabled(id) ||
      filter==="off" && !enabled(id) || filter==="custom" && modeOf(id)!=="跟随全局"))
      .sort((a,b)=>Number(favorited(b.id))-Number(favorited(a.id)));
  }
  function effectiveMode(id) {
    return modeOf(id)==="跟随全局" ? modeLabels[globalMode()] : modeOf(id);
  }
  function rowBody({id,name,comments,video}) {
    const output = outputOf(id);
    const values = ["both","text","media",...(video?["video"]:[])];
    const hot = draft.message.hot_comments;
    const advanced = Object.keys(channelFor).find(k=>channelFor[k]===id);
    const countPath = commentsPath+"."+id;
    return `<div class="row-body" id="settings-${id}">
      ${!enabled(id) ? '<div class="paused">已关闭，以下偏好会在开启后生效。</div>' : ""}
      <div class="row-fields">
        <label>输出内容${choice(values,values.map(key=>outputLabels[key]),output||"both",`data-output="${id}" aria-label="${name}输出内容"`)}</label>
        <label>发送方式${choice(fieldIndex.get(customModePath+"."+id).options,[`跟随全局 · ${modeLabels[globalMode()]}`,"逐条发送","合并转发"],modeOf(id),`data-delivery="${id}" id="${customModePath}.${id}" aria-label="${name}发送方式"`)}</label>
      </div>
      ${comments && output!=="media" ? `<div class="platform-comments">
        <span>热门评论</span>${toggle("hot-"+id,!!hot.count && !hot.excluded.includes(id),name+"热评",`data-hot="${id}" ${!hot.count?"disabled":""}`)}
        ${!hot.count ? action("message.hot_comments.count","先开启全局热评") : hot.excluded.includes(id) ? "" :
          `<label id="field-${countPath}">条数 ${numeric(fieldIndex.get(countPath))}</label><small>0 跟随全局（${escape(hot.count)} 条）</small>`}
      </div>` : ""}
      ${video && output==="video" ? "<small>视频只发媒体，普通图文仍可发送正文和热评。</small>" : ""}
      ${advanced ? renderGroup(advanced,"inline") : ""}
      <div class="row-links">${action("test","测试链接")}${action("message","全局消息设置")}</div>
    </div>`;
  }
  function platformRow(item) {
    const {id,name}=item;
    const on=enabled(id), star=favorited(id), open=expanded===id, selected=picked.has(id);
    return `<div class="platform-row ${on?"":"off"} ${open?"open":""} ${selected?"picked":""}" id="row-${id}">
      <div class="row-top">
        <label class="pick"><input type="checkbox" data-pick="${id}" aria-label="选择${name}" ${selected?"checked":""}></label>
        <button type="button" class="star icon-button" data-star="${id}" aria-pressed="${star}" aria-label="${star?"取消收藏":"收藏"}${name}" title="${star?"取消置顶":"收藏置顶"}">${icon("star",16)}</button>
        <button type="button" class="row-info" data-expand="${id}" aria-expanded="${open}" ${open?`aria-controls="settings-${id}"`:""}>
          <span class="identity">${logo(item)}<strong>${escape(name)}</strong></span>
          <span class="summary">${on?outputLabels[outputOf(id)]:"已关闭"}</span>
          <span class="how ${modeOf(id)!=="跟随全局"?"override":""}">${on?effectiveMode(id):"—"}</span>
        </button>
        ${toggle("on-"+id,on,name+"解析",`data-toggle="${id}"`)}
        <button type="button" class="icon-button arrow" data-expand="${id}" aria-label="${open?"收起":"展开"}${name}设置" aria-expanded="${open}">${icon("down",16)}</button>
      </div>
      ${open?rowBody(item):""}
    </div>`;
  }

  function renderPlatforms() {
    $("view").innerHTML = `${presetBar()}
      <section class="card directory">
        <div class="platform-toolbar">
          <div class="tools">
            <label class="search-box">${icon("search",17)}<input id="platformSearch" type="search" value="${escape(keyword)}" placeholder="搜索平台" aria-label="搜索平台"></label>
            ${choice(Object.keys(filters),Object.values(filters),filter,'id="filter" aria-label="筛选平台"')}
            <button class="button" id="batch" type="button">${icon("batch",16)}批量设置</button>
          </div>
          <div class="row-top table-head">
            <label class="pick"><input type="checkbox" id="pickPage" aria-label="全选筛选结果"></label>
            <span></span><div class="row-info"><span id="scopeLabel"></span><span>输出内容</span><span>发送方式</span></div>
            <span>解析</span>
          </div>
          <div class="selection" id="selection" hidden></div>
        </div>
        <div id="platformRows"></div>
      </section>`;
    renderRows();
  }
  function updateSelection(items=matchedPlatforms()) {
    const count = items.filter(({id})=>picked.has(id)).length;
    $("pickPage").checked = !!count && count===items.length;
    $("pickPage").indeterminate = count>0 && count<items.length;
    $("pickPage").disabled = !items.length;
    $("scopeLabel").textContent = `平台（${items.length}）`;
    $("selection").hidden = !picked.size;
    $("selection").innerHTML = `<span>已选 ${picked.size} 个${picked.size>count ? `（包含筛选外 ${picked.size-count} 个）` : ""}</span>
      <button type="button" class="link" id="clearPicked">清空选择</button>`;
    $("batch").disabled = !items.length && !picked.size;
  }
  function renderRows() {
    const items = matchedPlatforms();
    $("platformRows").innerHTML = items.map(platformRow).join("") || `<div class="empty">${filter==="favorite"?"点击平台旁的星标即可收藏置顶":"没有匹配的平台"}
      <button type="button" class="link" data-clear-filter>显示全部</button></div>`;
    updateSelection(items);
  }
  function refreshList(focus) {
    if (active==="parsers") {
      $("presets").outerHTML = presetBar();
      renderRows();
      if (focus) (document.querySelector(focus)||$("filter")).focus({preventScroll:true});
    }
    updateStatus();
  }
  function openBatch() {
    scope = picked.size ? [...picked] : matchedPlatforms().map(p=>p.id);
    if (!scope.length) return;
    sheet("batch",`批量设置 · ${scope.length} 个平台`,
      `<p>${picked.size?"已勾选":"当前筛选"}：${scope.map(id=>escape(nameOf(id))).join("、")}</p>
       <label>平台开关${choice(["","on","off"],["保持原设置","开启解析","关闭解析"],"",'id="batchOn"')}</label>
       <label>输出内容${choice(["","both","text","media","video"],["保持原设置",...Object.values(outputLabels)],"",'id="batchOutput"')}</label>
       <label>发送方式${choice(["","跟随全局","逐条发送","合并转发"],["保持原设置","跟随全局","逐条发送","合并转发"],"",'id="batchDelivery"')}</label>
       <label>热门评论${choice(["","on","off"],["保持原设置","允许热评","关闭热评"],"",'id="batchHot"')}</label>
       <small>不支持视频的平台会跳过视频专属选项。热评还需启用文本并设置全局条数。</small>`,
       '<button class="button" data-close>取消</button><button class="button primary" id="batchApply">应用到草稿</button>');
  }
  function editOutput(id,output) {
    const wasOn = enabled(id);
    setOutput(id,output);
    if (!wasOn) setEnabled(id,false);
  }
  function applyBatch() {
    const [on,output,delivery,hot] = ["batchOn","batchOutput","batchDelivery","batchHot"].map(id=>$(id).value);
    if (![on,output,delivery,hot].some(Boolean)) return closeSheet();
    let skipped = 0;
    for (const id of scope) {
      if (on) setEnabled(id,on==="on");
      if (output && (output!=="video" || platform(id).video)) editOutput(id,output);
      else if (output) skipped++;
      if (delivery) set(draft,customModePath+"."+id,delivery);
      if (hot && platform(id).comments) setComments(id,hot==="on");
    }
    closeSheet();
    picked.clear();
    refreshList();
    notice(`已处理 ${scope.length} 个平台${skipped?`，其中 ${skipped} 个跳过视频专属选项`:""}。${changes.length?"可点改动数量逐项核对。":"当前配置无变化。"}`);
  }
  function renderChoices(field) {
    const { path, options, labels } = field;
    const chosen = get(draft, path) || [];
    const many = options.length > 12;
    return `<div class="check-list" data-options="${path}">
      ${many ? `<div class="choice-tools"><label class="search-box">${icon("search", 16)}<input type="search"
        data-option-search="${path}" aria-label="筛选${escape(field.description)}" placeholder="搜索选项"></label>
        <span class="choice-count">已选 ${chosen.length} / ${options.length}</span>
        <button type="button" class="link" data-check="all">全选可见项</button>
        <button type="button" class="link" data-check="none">清空可见项</button></div>` : ""}
      <div class="chip-set">${options.map((value, i) => `<label class="chip" data-option-name="${escape((value + ' ' + (labels?.[i] || '')).toLowerCase())}">
        <input type="checkbox" value="${escape(value)}" data-list="${path}" ${chosen.includes(value) ? "checked" : ""}>
        <span>${icon("check", 14)}${escape(labels?.[i] ?? value)}</span></label>`).join("")}</div>
      <div class="empty" hidden>没有匹配的选项</div>
    </div>`;
  }

  function renderSecret(field) {
    const path = field.path;
    const original = get(baseline, path)?.configured;
    const value = get(draft, path);
    const clearing = value?.clear === true;
    const placeholder = clearing ? "保存后将清空" : original ? "已配置，留空保持不变" : "尚未配置";
    return `<div class="secret">
      <div class="secret-input">${icon("lock", 16)}<input id="${path}" type="password" autocomplete="new-password"
        placeholder="${placeholder}" data-key="${path}" value="${escape(typeof value === 'string' ? value : '')}" ${clearing ? "disabled" : ""}></div>
      ${original ? `<button type="button" class="link ${clearing ? "" : "danger"}" data-secret="${path}">${clearing ? "取消清空" : "清空"}</button>` : ""}
    </div>`;
  }
  function renderControl(field) {
    const { path, type, description } = field;
    const val = get(draft, path);
    const attrs = `id="${path}" aria-label="${escape(description)}" data-key="${path}"`;
    if (field.secret) return renderSecret(field);
    if (type === "bool") return toggle(path, val, description, `data-key="${path}"`);
    if (type === "list") {
      if (field.options) return renderChoices(field);
      const text = Array.isArray(val) ? val.join("\n") : val;
      return `<textarea rows="3" ${attrs} placeholder="每行填写一项" spellcheck="false">${escape(text)}</textarea>`;
    }
    if (type === "int" || type === "float") {
      const slider = field.slider;
      return slider ? `<div class="slider">
        <input type="range" min="${slider.min}" max="${slider.max}" step="${slider.step}" value="${escape(val)}"
          data-slider="${path}" aria-label="调整${escape(description)}">${numeric(field)}</div>` : numeric(field);
    }
    if (field.options) return choice(field.options, field.labels, val, attrs);
    if (field._special === "select_provider") {
      return `<input type="text" ${attrs} value="${escape(val)}" placeholder="跟随当前会话" list="providerIds">
        <datalist id="providerIds">${providers.map(id => `<option value="${escape(id)}"></option>`).join("")}</datalist>`;
    }
    return `<input type="text" ${attrs} value="${escape(val)}" autocomplete="off">`;
  }

  const hints = {
    [fieldsPath]:"只显示作品实际提供的字段，AI 总结需另行启用。",
    "message.hot_comments.count":"0 关闭所有热评。各平台可单独调整。",
    "message.media_display.video_send_mode":"单发大视频或转发被拒后补发时，也使用这个格式。",
    "message.media_display.onebot_video_transport":"合并转发时小视频可直接随消息上传。跨容器无法共享目录时，可选分块优先。",
    "message.media_display.forward_video_limit_mb":"达到此大小时视频单发，正文和热评仍可合并。填 0 关闭拆分。",
    "message.media_display.audio_send_mode":"音频始终单独发送。",
    "message.media_display.interleave_images":"适用于支持图文混排的文章。",
    "message.retry.minutes":"仅保留被明确拒绝的媒体。填 0 关闭补发。",
    "download.max_video_size_mb":"超过上限跳过视频，保留其他可用内容。",
    "download.large_video_threshold_mb":"超过此值，整条作品逐条发送。填 0 关闭。",
    "message.text_metadata.render_paginate":"长正文和仓库 README 截图可分页。",
    "admin.debug":"保存后常驻开启，也可从侧栏临时调试。",
    "admin.debug_chat":"在会话结果前后各发送一条带插件名的标记。",
    "trigger.auto_parse":"关闭后，需使用下方关键词触发。",
    "download.cache_dir":"仅 Docker 环境读取此路径。",
    "download.onebot_video_timeout_seconds":"超时后不重复发送。填 0 沿用适配器的等待时间。",
    "permissions.admin_id":"管理员不受名单限制。",
    "bilibili_enhanced.use_cookie":"登录后可选择画质和管理员协助。",
    "translation.summary_categories":"选择类型后，会调用配置的模型。",
    "parse_rate_limit.same_link.reuse_results":"同一作品解析一次。已完成就再发，处理中会提示稍候。",
    "parse_rate_limit.same_link.window_seconds":"同时控制结果保留时长。填 0 关闭复用和同链接限制。",
    "parse_rate_limit.same_link.max_count":"同一链接最多重新解析的次数，0 不限制。",
    "parse_rate_limit.same_user.max_count":"0 关闭同一用户的限制。",
    "proxy.address":"留空使用直连。",
  };
  function helpButton(field,title="") {
    return field.hint ? `<button class="help ${title?"link":"icon-button"}" type="button" data-help="${field.path}" aria-label="了解${escape(fieldTitle(field))}">${icon("help",15)}${title}</button>` : "";
  }
  function renderField(field) {
    const {path,type} = field;
    const choices = type==="list" && field.options;
    const cls = choices ? "wide" : type==="bool" ? "binary" : "";
    const small = hints[path] || (field.hint?.length<=29 ? field.hint : "");
    return `<div class="field ${cls}" data-field="${path}" id="field-${path}" ${visibleField(path)?"":"hidden"}>
      <div class="field-label"><label ${choices?"":`for="${path}"`}>${escape(fieldTitle(field))}</label>
        ${field.hint!==small ? helpButton(field) : ""}
        ${small?`<p>${escape(small)}</p>`:""}</div>
      <div class="control">${renderControl(field)}</div></div>`;
  }
  const folded = new Set(["translation","message.reaction","message.opening","message.archive","message.retry","download",
    "proxy","media_relay","parse_rate_limit","permissions.blacklist","permissions.whitelist","bilibili_enhanced.admin_assist"]);
  function renderGroup(path,style="card") {
    const group = fieldIndex.get(path);
    const children = Object.keys(group.items).map(k=>fieldIndex.get(path+"."+k)).filter(f=>f &&
      ![customModePath,commentsPath,excludedPath,modePath].includes(f.path));
    const base = children.filter(f=>f.type!=="object").map(renderField).join("");
    const nested = children.filter(f=>f.type==="object").map(f=>renderGroup(f.path,"subgroup")).join("");
    let extra = "";
    if (path==="message.packing") {
      extra = `<div id="field-${modePath}" class="modes">${fieldIndex.get(modePath).options.map((value,i)=>
        `<label class="mode"><input name="sendMode" type="radio" value="${escape(value)}" ${globalMode()===i?"checked":""}>
        <span class="mode-body">${icon(modeIcons[i],18)}<strong>${modeLabels[i]}</strong><small>${modeDescriptions[i]}</small></span></label>`).join("")}</div>
        <small class="note">合并转发适用于 OneBot v11，其他适配器逐条发送。音频和大文件单发。</small>`;
    }
    const help = path==="message.hot_comments" ? `<div class="note">${action("parsers","按平台设置热评")}</div>` :
      path==="parse_rate_limit.same_link" ? `<div class="reuse-box">
        <div class="reuse-presets">${[[600,"10 分钟"],[1800,"30 分钟"],[3600,"1 小时"],[21600,"6 小时"],[86400,"1 天"]].map(([seconds,name])=>
          `<button type="button" data-retention="${seconds}">${name}</button>`).join("")}</div>
        <small id="reuseExample"></small></div>` :
      path==="message.media_display" ? '<div id="videoRules" class="video-rules"></div>' :
      path==="message.retry" ? '<p class="note">由原请求人或管理员在同一会话引用失败提示补发。回执不明时请先核对聊天记录。重载插件会清空补发记录。</p>' :
      path==="admin" ? `<div class="debug-sample"><strong>调试消息示例</strong><p>【媒体解析中枢】#a13f02 开始</p>
        <small>解析结果在两条标记之间发送，可按编号查找日志。</small><p>【媒体解析中枢】#a13f02 结束 · 解析成功 1/1 · 2.30 秒</p></div>` : "";
    const title = escape(fieldTitle(group));
    const content = extra + (path==="message.packing"?nested+base:base+nested) + help;
    const attrs = `class="${style} group" id="field-${path}" data-group="${path}" ${visibleField(path)?"":"hidden"}`;
    if (folded.has(path)) {
      return `<details ${attrs}><summary><strong>${title}</strong>${icon("down",17)}</summary>
        ${helpButton(group,"查看说明")}${content}</details>`;
    }
    return `<section ${attrs}><h2>${title}${helpButton(group)}</h2>${content}</section>`;
  }
  function refreshConditions() {
    for (const el of $("view").querySelectorAll("[data-field],[data-group]")) {
      el.hidden = !visibleField(el.dataset.field || el.dataset.group);
    }
    if ($("noMedia")) $("noMedia").hidden = visibleField("message.media_display");
    if ($("noText")) $("noText").hidden = visibleField("message.text_metadata");
    if ($("reuseExample")) {
      const {window_seconds:seconds,reuse_results:reuse,max_count:max}=draft.parse_rate_limit.same_link;
      const span=seconds%86400===0 ? seconds/86400+" 天" : seconds%3600===0 ? seconds/3600+" 小时" :
        seconds%60===0 ? seconds/60+" 分钟" : seconds+" 秒";
      $("reuseExample").textContent=seconds>0 && reuse ?
        `准备好后保留 ${span}。再次分享直接发送正文、评论和可用媒体，重复发送不延长保留时间。` :
        seconds>0 && max>0 ? `不复用结果。${span}内同一链接最多解析 ${max} 次。` :
          "关闭结果复用与同链接限频。正在解析的作品仍会提示稍候。";
      for (const option of document.querySelectorAll("[data-retention]")) {
        option.setAttribute("aria-pressed",Number(option.dataset.retention)===seconds);
      }
    }
    if ($("videoRules")) {
      const mb = (value,op) => value>0 ? op+value+" MB" : "已关闭";
      $("videoRules").innerHTML = '<strong>视频大小如何影响发送</strong>' + [
        ["跳过视频", mb(draft.download.max_video_size_mb,"超过 "), "download.max_video_size_mb"],
        ["仅视频单发", mb(draft.message.media_display.forward_video_limit_mb,"达到 "), "message.media_display.forward_video_limit_mb"],
        ["整条作品逐条发", mb(draft.download.large_video_threshold_mb,"超过 "), "download.large_video_threshold_mb"],
      ].map(([label,value,path])=>`<div><span>${label}</span>${action(path,escape(value))}</div>`).join("")+
        '<small>先检查下载上限，再判断整条作品和其中的视频是否需要单发。拆分仅影响合并转发。</small>';
    }
    if ($("risks")) $("risks").innerHTML = risks().map(([msg,target]) =>
      `<div class="notice warning">${icon("info")}<span>${escape(msg)}</span>${action(target)}</div>`).join("");
  }
  function commandConflict() {
    const {retry,archive,text_metadata:meta} = draft.message;
    if (!retry.minutes) return "";
    const bili = draft.bilibili_enhanced;
    const login = bili.use_cookie && bili.admin_assist.enable ? bili.admin_assist.command.trim().toLowerCase() : "";
    const used = new Set([draft.admin.clean_cache_keyword.trim() || "清理媒体",archive.command,meta.original_keyword,
      meta.link_keyword,...draft.trigger.keywords].map(v=>v.trim()));
    for (const key of ["video","image"]) {
      const value=retry[key].trim();
      if (!value) continue;
      if (used.has(value) || value.toLowerCase()===login) return "message.retry."+key;
      used.add(value);
    }
    return "";
  }
  function risks() {
    const items = [];
    const conflict = commandConflict();
    if (conflict) items.push(["补发关键词与其他指令重复，请更换或留空关闭。",conflict]);
    if (!onPlatforms().length) items.push(["全部平台已关闭，无法解析新链接。","parsers"]);
    if (!draft.trigger.auto_parse && !draft.trigger.keywords.some(v=>v.trim())) items.push(["自动解析已关闭，也没有可用的手动触发关键词。","trigger.keywords"]);
    const list = draft.permissions.whitelist;
    if (list.enable && !list.user.length && !list.group.length) items.push(["白名单为空，只有管理员可以触发解析。","permissions.whitelist.user"]);
    const {packing,text_metadata:meta,hot_comments:hot} = draft.message;
    if (globalMode()===2 && !Object.values(packing.thresholds).some(n=>n>0)) items.push(["所有合并条件均为 0，将逐条发送。",thresholdsPath]);
    if (onPlatforms().some(p=>outputOf(p.id)==="text") && !meta.fields.length && !hot.count) items.push(["仅文本平台没有选择显示内容。",fieldsPath]);
    return items;
  }
  function renderView() {
    stopActivity();
    $("title").textContent = sections[active][0];
    renderNav();
    const withPreview = ["parsers","message"].includes(active);
    $("layout").classList.toggle("with-preview",withPreview);
    $("preview").hidden = $("peek").hidden = !withPreview;
    if (active==="parsers") renderPlatforms();
    if (active==="message") {
      $("view").innerHTML = `<div id="risks"></div>${renderGroup("message.packing")}
        <div class="card group">${renderField(fieldIndex.get("message.quote_user_message"))}</div>
        <div class="notice info" id="noText"><span>当前没有平台发送文本，正文和热评设置已收起。</span>${action("parsers","选择输出内容")}</div>
        ${renderGroup("message.text_metadata")}${renderGroup("message.hot_comments")}
        <div class="notice info" id="noMedia"><span>当前没有平台发送媒体，格式设置已收起。</span>${action("parsers","选择输出内容")}</div>
        ${["message.media_display","message.retry","message.opening","message.reaction","message.archive","translation"].map(p=>renderGroup(p)).join("")}`;
    }
    if (active==="trigger") $("view").innerHTML = '<div id="risks"></div>' + groups.trigger.map(p=>renderGroup(p)).join("");
    if (active==="system") $("view").innerHTML = checkCard() + groups.system.map(p=>renderGroup(p)).join("");
    if (active==="test") renderTest();
    refreshConditions();
    updateStatus();
  }

  // 用人能核对的单位展示改动，不把凭据或名单抄到对照表里。
  const listPaths = new Set(["parsers.text_platforms","parsers.media_platforms","parsers.video_without_text",
    "parsers.disabled_platforms","parsers.favorites",excludedPath]);
  function displayValue(field,val) {
    if (field.secret) return val?.clear ? "待清空" : typeof val==="string" ? "已更新" : val?.configured ? "已配置" : "未设置";
    if (field.path.startsWith("permissions.") && field.type!=="bool")
      return Array.isArray(val) ? `${val.length} 个 ID` : val ? "已填写" : "未填写";
    if (["proxy.address","media_relay.callback_url","translation.llm.custom_provider.base_url","download.cache_dir"].includes(field.path))
      return val ? "已填写（隐藏）" : "未填写";
    if (field.type==="bool") return val ? "开启" : "关闭";
    if (field.path===modePath) return modeLabels[field.options.indexOf(val)];
    if (field.path.startsWith(commentsPath+".")) return val===0 ? "跟随全局" : `${val} 条`;
    if (Array.isArray(val)) return val.map(v=>field.labels?.[field.options?.indexOf(v)] || v).join("、") || "无";
    return val==null || val==="" ? "未填写" : String(val);
  }
  function changeRows() {
    const rows = [];
    if (changes.some(path=>listPaths.has(path))) for (const {id,name} of platforms) {
      const mode = cfg => {
        const p = cfg.parsers, text = p.text_platforms.includes(id), media = p.media_platforms.includes(id);
        return text && media ? p.video_without_text.includes(id) ? outputLabels.video : outputLabels.both :
          text ? outputLabels.text : media ? outputLabels.media : "未选择";
      };
      const old = mode(baseline), now = mode(draft);
      if (old!==now || baseline.parsers.video_without_text.includes(id)!==draft.parsers.video_without_text.includes(id))
        rows.push({label:name+" · 输出内容",target:"platform:"+id,old,now,undo:()=>{
          for (const key of ["text_platforms","media_platforms","video_without_text"]) setMembership(key,id,baseline.parsers[key].includes(id));
        }});
      for (const [path,title,labels] of [
        ["parsers.disabled_platforms","平台开关",["开启","关闭"]],["parsers.favorites","收藏",["未收藏","已置顶"]],
        [excludedPath,"热门评论",["允许","关闭"]],
      ]) {
        const before = get(baseline,path).includes(id), after = get(draft,path).includes(id);
        if (before===after) continue;
        rows.push({label:name+" · "+title,target:"platform:"+id,old:labels[+before],now:labels[+after],
          undo:()=>path===excludedPath ? setComments(id,!before) : setMembership(path.slice(8),id,before)});
      }
    }
    for (const path of changes) {
      if (listPaths.has(path)) continue;
      const field = fieldIndex.get(path), name = platformFor(path);
      const label = path.startsWith(customModePath+".") ? nameOf(name)+" · 发送方式" :
        path.startsWith(commentsPath+".") ? nameOf(name)+" · 热评条数" :
        (name ? nameOf(name) : fieldTitle(fieldIndex.get(field.parent)))+" · "+fieldTitle(field);
      const old = displayValue(field,get(baseline,path)), now = displayValue(field,get(draft,path));
      rows.push({label,target:path,old,now:old===now ? now+"（已变更）" : now,
        undo:()=>set(draft,path,structuredClone(get(baseline,path)))});
    }
    return rows;
  }
  function showChanges() {
    const rows = changeRows();
    if (!rows.length) return closeSheet();
    const pos = $("sheet").open ? $("sheetContent").scrollTop : 0;
    sheet("changes",`待保存 · ${rows.length} 项改动`,rows.map(({label,target,old,now},i)=>
      `<div class="change-line"><div><button type="button" data-jump="${escape(target)}">${escape(label)}${icon("right",13)}</button>
      <div><span>${escape(old)}</span> → <b>${escape(now)}</b></div></div>
      <button type="button" class="link" data-revert="${i}" aria-label="撤销${escape(label)}">${icon("undo",14)}撤销</button></div>`).join(""),
      `<button class="button" data-close>继续编辑</button><button class="button primary" id="saveSheet">${preview?"保存预览":"保存并应用"}</button>`);
    $("sheetContent").scrollTop = pos;
  }
  function sceneOptions(id) {
    if (["netease","ximalaya"].includes(id)) return {audio:"音频"};
    return platform(id)?.video ? {video:"视频",large:"大视频",gallery:"图文"} : {gallery:"图文"};
  }
  function chooseExample(id) {
    example = id;
    const scenes = sceneOptions(id);
    if (!Object.hasOwn(scenes,scene)) scene = Object.keys(scenes)[0];
  }
  function messageExample() {
    const id = example;
    const {text_metadata:meta,media_display:media,packing,opening} = draft.message;
    const {translation} = draft;
    const show = key => meta.fields.includes(key);
    const video = scene==="video" || scene==="large", audio = scene==="audio", gallery = scene==="gallery";
    const size = scene==="large" ? 55.2 : 12.6;
    const text = outputKey("text_platforms",id) && !(video && outputOf(id)==="video");
    const rich = outputKey("media_platforms",id);
    const comments = text ? commentCount(id) : 0;
    const images = !rich ? 0 : gallery ? 3 : video && media.video_cover_only ? 1 : 0;
    const seconds = scene==="large" ? 180 : 45;
    const requestedClip = video && rich && !images;
    const maxSize = draft.download.max_video_size_mb;
    const maxSeconds = draft.download.max_video_duration_seconds;
    const overDuration = requestedClip && maxSeconds>0 && seconds>maxSeconds;
    const overSize = requestedClip && maxSize>0 && size>maxSize;
    const hasClip = requestedClip && !overDuration && !overSize;
    const title = audio ? "晚风电台 · 城市漫步" : "下班后，去海边看日落";
    const summary = show("summary") && (video ? id==="bilibili" && translation.video_summary_enabled :
      gallery && translation.summary_categories.length>0);
    const body = text ? [
      show("title") && `<b>${title}</b>`,
      (show("author") || show("timestamp")) && `<small>${[show("author") && "小岛日记",show("timestamp") && "今天 18:30"].filter(Boolean).join(" · ")}</small>`,
      show("body") && `<span>${audio?"这一期，聊聊夏夜里听到的声音。":"沿着海岸线散步，刚好遇见晚霞。"}</span>`,
      summary && "<span>AI 总结 · 记录傍晚的城市风景</span>",
      show("original_link") && `<span class="fake-link">${nameOf(id)} · 原始链接 ↗</span>`,
    ].filter(Boolean).join("") : "";
    const card = meta.render_to_image && text && !!body;
    const picture = `<div class="scenery" aria-hidden="true"><i></i></div>`;
    const nodes = [];
    const cardClass = meta.render_to_image ? "render-card theme-"+fieldIndex.get("message.text_metadata.render_style").options.indexOf(meta.render_style) : "";
    const combineComments = card && comments && !meta.render_separate_sections;
    const sampleComment = `<strong>热评 · 最多 ${escape(comments)} 条</strong><span>小雨　这期我喜欢！</span>`;
    if (body) nodes.push(`<div class="bubble ${cardClass}">
      ${card && meta.render_layout==="分享卡" && meta.share_cover && rich && !audio ? picture : ""}${body}
      ${combineComments?`<div class="comments">${sampleComment}</div>`:""}
      ${card?`<small>${escape(meta.render_layout)} · ${escape(meta.render_style)}</small>`:""}</div>`);
    if (comments && !combineComments) nodes.push(`<div class="bubble comments ${cardClass}">${sampleComment}</div>`);
    const cut = packing.thresholds;
    const mode = effectiveMode(id);
    const limit = draft.download.large_video_threshold_mb;
    const largeLink = hasClip && limit>0 && size>limit;
    const separate = hasClip && media.forward_video_limit_mb>0 && size>=media.forward_video_limit_mb;
    const clips = Number(hasClip && !separate);
    const total = nodes.length + images + clips;
    const imageCount = images + (meta.render_to_image ? nodes.length : 0);
    const merged = !largeLink && (mode===modeLabels[1] || (mode===modeLabels[2] &&
      [[imageCount,cut.image_count],[clips,cut.video_count],[total,cut.node_count]].some(([n,t])=>t>0 && n>=t)));
    function file(mark,label,info) {
      return `<div class="bubble attachment"><span>${icon(mark,21)}</span><div><strong>${label}</strong><small>${info}</small></div></div>`;
    }
    let singleClip = "";
    if (hasClip) {
      const clip = (!merged || separate) && media.video_send_mode==="文件" ? file("file",title+".mp4",`视频文件 · ${size} MB`)
        : `<div class="bubble sample-video"><div class="scenery" aria-hidden="true">${icon("play",29)}</div><small>可播放视频 · ${size} MB</small></div>`;
      if (merged && separate) singleClip = clip;
      else nodes.push(clip);
    }
    if (images) {
      const perImage = media.image_send_mode==="逐张发送";
      const label = video ? "视频封面" : perImage ? "逐张发送" : "多图一条";
      nodes.push(`<div class="bubble sample-images"><div class="pictures ${perImage?"apart":""}">${picture.repeat(images)}</div><small>${label} · ${images} 张</small></div>`);
    }
    const song = rich && (audio || gallery && id==="douyin" && media.send_douyin_music);
    const music = song ? file("music",media.audio_send_mode==="语音" ? ")))  32″" : audio ? title+".mp3" : "图集背景音乐.mp3",
      media.audio_send_mode==="语音" ? "单独发送语音" : "音频文件 · 单独发送") : "";
    if (!enabled(id)) return `<div class="preview-empty">${nameOf(id)}解析已关闭${action("platform:"+id,"查看平台")}</div>`;
    const empty = !nodes.length && !music && !singleClip;
    const reason = overDuration ? `${seconds} 秒超过 ${maxSeconds} 秒上限` : `${size} MB 超过 ${maxSize} MB 上限`;
    const kept = [body && "正文",comments && "可用热评"].filter(Boolean).join("及");
    const limitMessage = overSize || overDuration ? `<div class="preview-limit warning"><strong>跳过视频${kept?"，保留"+kept:""}</strong>
      <small>${escape(reason)}${empty?"，没有其他可发送的内容":""}</small>
      ${action(overDuration?"download.max_video_duration_seconds":"download.max_video_size_mb","调整限制")}</div>` : "";
    if (empty) return limitMessage || `<div class="preview-empty">当前没有可预览的内容${action("platform:"+id,"检查输出选项")}</div>`;
    const forward = merged && nodes.length && !(singleClip && nodes.length===1 && !card);
    const output = forward ? `<div class="forward"><strong>${icon("merge",15)} 合并转发${hasClip && !separate ? " · 含视频" : ""}</strong>${nodes.join("")}</div>` : nodes.join("");
    const debugOn = (draft.admin.debug || until>Date.now()) && draft.admin.debug_chat;
    return `${limitMessage}<div class="mock-head">${logo(platform(id))}<div><strong>媒体解析中枢</strong>
       <small>${nameOf(id)} · ${mode===modeLabels[2]?"按条件 · ":""}${forward ? (singleClip?"合并转发，视频单发":"合并转发") : "逐条发送"}</small></div></div>
      ${debugOn?'<small>【媒体解析中枢】#a13f02 开始</small>':""}
      ${opening.enable && opening.content?`<div class="bubble">${escape(opening.content.slice(0,88))}</div>`:""}
      ${draft.message.quote_user_message && !forward && body?'<small>↪ 引用原消息</small>':""}
      ${output}${singleClip}${music}
      ${debugOn?'<small>【媒体解析中枢】#a13f02 结束</small>':""}`;
  }
  function previewMarkup() {
    const scenes = sceneOptions(example);
    return `<div class="preview-head"><h2>${icon("eye",18)} 消息预览</h2><small>示例数据</small></div>
      <div class="preview-tools">
        ${choice(platforms.map(p=>p.id),platforms.map(p=>p.name),example,'data-example aria-label="预览平台"')}
        ${Object.keys(scenes).length>1?choice(Object.keys(scenes),Object.values(scenes),scene,'data-scene aria-label="预览作品类型"'):""}
      </div>
      <div class="conversation">${messageExample()}</div>
      <div class="preview-end"><small>按草稿模拟 OneBot v11 消息，实际内容以作品和协议端为准。</small>${action("test","用真实链接测试")}</div>`;
  }
  function refreshPreview() {
    if ($("preview").hidden) return;
    const markup = previewMarkup();
    $("preview").innerHTML = markup;
    if ($("sheet").open && dialogType==="preview") $("sheetContent").innerHTML = markup;
  }

  let debug = {}, until = 0, records = [], checks = [], job = null, lastTest = "";
  let timer, testText = "", trialDownload = true, checking = false, sending = false, debugging = false;
  function setDebug(state) {
    debug = state || {permanent:baseline.admin.debug,chat:baseline.admin.debug_chat};
    until = debug.remaining>0 ? Date.now()+debug.remaining*1000 : 0;
    $("debugPanel").innerHTML = `<div><span>${icon("tune",16)}调试模式</span>
      ${toggle("quickDebug",draft.admin.debug,"常驻调试","")}</div>
      <small id="quickHint">${changes.includes("admin.debug")?"保存后生效":debug.permanent?"已常驻开启":"常驻调试"}</small>
      <button type="button" class="button" data-debug-timer></button>`;
    tickDebug();
  }
  function tickDebug() {
    const left = Math.max(0,Math.ceil((until-Date.now())/1000));
    const clock = `${Math.floor(left/60)}:${String(left%60).padStart(2,"0")}`;
    for (const button of document.querySelectorAll("[data-debug-timer]")) {
      const label = left ? `结束调试 ${clock}` : debug.permanent ? "常驻调试中" : "调试 10 分钟";
      if (button.textContent.trim()!==label) button.innerHTML = icon("clock",15)+`<span>${label}</span>`;
      button.disabled = debugging || pending || !!debug.permanent || preview;
      button.classList.toggle("running",!!left);
      button.title = preview ? "请在 AstrBot 中使用临时调试" : left ? "立即关闭临时调试" :
        debug.permanent ? "关闭常驻调试并保存后可使用" : `立即生效，到期自动关闭。${debug.chat?"会在会话中发送调试标记":"仅写入日志"}`;
    }
    if (until && !left) {
      until=0;
      refreshPreview();
    }
  }
  async function toggleDebug() {
    if (debugging || preview || debug.permanent) return;
    const enabled = !(until>Date.now());
    debugging=true;
    tickDebug();
    try {
      const state = unwrap(await bridge.apiPost("settings/debug",{enabled}));
      setDebug(state);
      refreshPreview();
      notice(enabled?`临时调试已开启，10 分钟后自动关闭。${state.chat?"会话中会显示开始和结束标记。":"仅写入日志。"}`:"已关闭临时调试。","success");
    } catch (error) {
      notice(error.message || "切换调试失败","error","admin.debug");
    } finally {
      debugging=false;
      tickDebug();
    }
  }
  function checkCard() {
    return `<section class="card group" id="environment">
      <div class="card-title"><h2>环境检查</h2><button id="runCheck" class="button" type="button" ${checking||preview||pending||reloadRequired||stale?"disabled":""}>${icon("gauge")}${checking?"检查中…":"开始检查"}</button></div>
      <small class="note">${preview?"离线预览不连接服务器。":"检查 FFmpeg、缓存、代理和登录状态。只读取已生效设置。"}</small>
      ${checks.map(c=>`<div class="check-row"><strong>${escape(c.label)}</strong><span class="pill ${escape(c.status)}">${({success:"通过",warning:"需检查",error:"异常",info:"提示"})[c.status]}</span>
        <span>${escape(c.detail)}</span>${action(c.target,"设置")}</div>`).join("")}</section>`;
  }
  async function runCheck() {
    if (checking || preview || pending || reloadRequired || stale) return;
    checking=true;
    $("environment").outerHTML=checkCard();
    try {
      const result=unwrap(await bridge.apiPost("settings/check",{}));
      checks=result.checks;
    } catch (error) {
      notice(error.message || "检查失败，请稍后重试","error","system");
    } finally {
      checking=false;
      if ($("environment")) $("environment").outerHTML=checkCard();
    }
  }
  const labelFor = {success:"成功",skip:"跳过",warning:"需检查",error:"失败"};
  const duration = ms => ms>=1000 ? (ms/1000).toFixed(2)+" 秒" : ms+" 毫秒";
  function recordDetails(entry) {
    return `<ol class="steps">${entry.steps.map(step=>`<li><div><strong>${escape(step.phase)}</strong>
      <small>${escape(step.detail)}</small></div><small>+${escape(duration(step.ms))}</small></li>`).join("")}</ol>
      ${action(entry.target,entry.target==="test"?"重新测试":"检查设置")}`;
  }
  let chats = [], recordQuery = "", recordState = "", polling = false, repeatPoll = false;
  let activityEpoch = 0;
  const expandedRecords = new Set();
  function matchesRecord(entry) {
    const query=recordQuery.trim().replace(/^#/,"").toLowerCase();
    if (recordState && (entry.status || "running")!==recordState) return false;
    return !query || entry.id.toLowerCase().includes(query) ||
      entry.platforms.some(id=>platform(id)?.search.includes(query));
  }
  function renderActivity() {
    const list=$("records");
    if (!list) return;
    const live=chats.filter(matchesRecord);
    const filtered=records.filter(matchesRecord);
    $("recordCount").textContent = (live.length ? `${live.length} 个处理中 · ` : "") + `${filtered.length} 条记录`;
    $("liveChats").innerHTML=live.map(entry=>`<div class="chat-active">
      <div><strong>${escape(entry.platforms.map(nameOf).join("、") || "会话")}</strong>
        <small>#${escape(entry.id.slice(0,6))}</small></div>
      <div><span>${entry.group?escape(entry.group)+" · ":""}${escape(entry.phase)}</span>
        <small>本阶段 ${duration(entry.phase_ms)}</small></div>
      <span class="live-time">已用 ${duration(entry.ms)}</span></div>`).join("");
    // 只在历史或筛选发生变化时更新节点，保留展开项、键盘焦点和已选文字。
    const signature=JSON.stringify([filtered,!!live.length,!!recordQuery,recordState]);
    if (list._signature!==signature) {
      list._signature=signature;
      for (const item of list.querySelectorAll("details")) {
        if (item.open) expandedRecords.add(item.dataset.entry);
        else expandedRecords.delete(item.dataset.entry);
      }
      for (const id of expandedRecords) if (!records.some(r=>r.id===id)) expandedRecords.delete(id);
      const empty=live.length ? "" : `<div class="empty">${recordQuery || recordState?"没有匹配的记录，试试其他编号或状态。":"暂无记录。测试一条链接或向机器人发送分享消息。"}</div>`;
      list.innerHTML=filtered.map(entry=>{
        const label=entry.platforms.map(nameOf).join("、") || "未识别平台";
        const date=new Date(entry.time).toLocaleString("zh-CN",{month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",second:"2-digit",hour12:false});
        return `<details data-entry="${escape(entry.id)}" ${expandedRecords.has(entry.id)?"open":""}>
          <summary><div><strong>${escape(label)}</strong>${entry.steps.some(step=>step.phase==="复用已解析结果")?'<span class="reuse-flag">缓存复用</span>':""}<small>${entry.source==="test"?"面板测试":"会话"} · ${escape(date)} · ${escape(duration(entry.ms))} · #${escape(entry.id.slice(0,6))}</small>
            <div>${escape(entry.summary)}</div></div><span class="pill ${entry.status==="skip"?"info":escape(entry.status)}">${labelFor[entry.status]}</span>${icon("down",16)}</summary>
            ${recordDetails(entry)}</details>`;
      }).join("") || empty;
    }
    const result=records.find(r=>r.id===lastTest);
    $("runTest").disabled=!!job || sending || pending || preview || reloadRequired || stale;
    $("runTest").textContent=job || sending ? "测试中…" : "开始测试";
    const markup=job ? `<div class="loading"><i></i>${escape(job.phase)} · ${duration(job.ms)}</div>` :
      result ? `<div class="notice ${result.status==="skip"?"info":escape(result.status)}"><span>${escape(result.platforms.map(nameOf).join("、"))} ${escape(result.summary)} · ${duration(result.ms)}</span></div>
        ${recordDetails(result)}` : "";
    if ($("testResult")._markup!==markup) {
      $("testResult")._markup=markup;
      $("testResult").innerHTML=markup;
    }
  }
  const canPoll = () => !preview && !pending && active==="test" && !document.hidden && !!$("records");
  function stopActivity() {
    clearTimeout(timer);
    activityEpoch++;
    repeatPoll=false;
  }
  async function pollActivity() {
    clearTimeout(timer);
    if (!canPoll()) return;
    if (polling) { repeatPoll=true; return; }
    polling=true;
    const epoch=activityEpoch;
    let delay=4000;
    try {
      const result=unwrap(await bridge.apiGet("settings/activity",{}));
      if (epoch!==activityEpoch || !canPoll()) return;
      records=result.history || [];
      chats=result.chats || [];
      job=result.running;
      if (job) lastTest=job.id;
      if (result.debug && (result.debug.permanent!==debug.permanent || result.debug.chat!==debug.chat ||
          Math.abs((result.debug.remaining || 0)-Math.max(0,until-Date.now())/1000)>2)) setDebug(result.debug);
      const changed=!!result.revision && result.revision!==revision;
      if (changed!==stale || (typeof result.reload_required==="boolean" && result.reload_required!==reloadRequired)) {
        stale=changed;
        reloadRequired=result.reload_required===true;
        updateStatus();
      }
      renderActivity();
      $("pollError").hidden=true;
      if (job || chats.length) delay=1000;
    } catch {
      if (epoch===activityEpoch && canPoll()) $("pollError").hidden=false;
      delay=8000;
    } finally {
      polling=false;
      if (canPoll()) timer=setTimeout(pollActivity,repeatPoll ? 0 : delay);
      repeatPoll=false;
    }
  }
  async function runTest() {
    if (preview || job || sending || pending || reloadRequired || stale) return;
    const text=$("testLink").value.trim();
    if (!text) {
      $("testLink").focus();
      return notice("请先粘贴一条作品分享链接。","warning");
    }
    sending=true;
    lastTest="";
    renderActivity();
    notice();
    try {
      const result=unwrap(await bridge.apiPost("settings/test",{text,download:trialDownload,revision}));
      lastTest=result.id;
      job={id:lastTest,phase:"识别链接",ms:0};
    } catch (error) {
      notice(error.message || "无法启动测试，请重新读取配置。","error","reload","重新读取");
    } finally {
      sending=false;
      renderActivity();
      await pollActivity();
    }
  }
  function renderTest() {
    $("view").innerHTML=`<section class="card group probe">
      <div class="card-title"><h2>单条链接测试</h2><button type="button" class="button" data-debug-timer></button></div>
      <small>${preview?"离线预览不访问平台，请在 AstrBot 面板中使用真实测试。":"使用已生效配置，不检查会话权限与关键词，不发消息，也不调用 AI。"}</small>
      <div id="draftTip" class="notice warning">当前有未保存的修改。请保存后再验证新配置。</div>
      <textarea id="testLink" aria-label="分享链接" rows="3" maxlength="4096" spellcheck="false" placeholder="粘贴一条公开作品链接、分享文案或 BV 号">${escape(testText)}</textarea>
      <div class="probe-actions"><label><input type="checkbox" id="trialDownload" ${trialDownload?"checked":""}>试下载媒体</label>
        <button type="button" id="runTest" class="button primary">开始测试</button></div>
       <small class="note">每类媒体试读首项，每个地址最多 8 KiB。可读取仅表示地址有效，不能确认整份文件能否下载或送达。</small>
      <div id="testResult" aria-live="polite"></div>
      </section>
      <section class="card group"><div class="card-title"><h2>最近解析</h2><small id="recordCount"></small>
        <button type="button" class="link" id="refreshLog" ${preview?"disabled":""}>${icon("refresh",15)}刷新</button></div>
        <small class="note">${preview && (records.length || chats.length)?"以下为离线示例，方便体验筛选和排查。":"页面可见时自动更新。仅在内存保留最近 30 条，重载后清空。"}不记录消息、链接和用户 ID。</small>
        <div class="record-filters">
          <label class="search-box">${icon("search",16)}<input type="search" id="recordQuery" placeholder="调试编号或平台" aria-label="按调试编号或平台筛选" value="${escape(recordQuery)}"></label>
          ${choice(["","running","error","warning","skip","success"],["全部状态","处理中","失败","需检查","跳过","成功"],recordState,'id="recordState" aria-label="按解析状态筛选"')}
        </div>
        <div id="pollError" class="notice warning" hidden>记录更新失败，稍后自动重试。</div>
        <div id="liveChats"></div>
        <div id="records"></div></section>${checkCard()}`;
    renderActivity();
    tickDebug();
    pollActivity();
  }
  function openMenu(isOpen) {
    const drawer = isOpen && window.matchMedia("(max-width: 940px)").matches;
    document.body.classList.toggle("drawer", drawer);
    $("shade").hidden = !drawer;
    $("openMenu").setAttribute("aria-expanded", String(drawer));
    $("main").inert = drawer;
    $("sidebar").inert = !isOpen && window.matchMedia("(max-width: 940px)").matches;
    if (drawer) $("closeMenu").focus();
  }
  function switchSection(section) {
    $("search").value = "";
    $("matches").hidden = true;
    openMenu(false);
    active = section;
    notice();
    renderView();
    window.scrollTo(0, 0);
  }

  function jumpTo(path) {
    if (path==="reload") return $("reload").click();
    if (sections[path]) return switchSection(path);
    const initial=path;
    let reason="";
    for (let i=0;i<6;i++) {
      const dep=precondition(path);
      if (!dep) break;
      path=dep;
      reason=`请先调整「${fieldIndex.get(dep)?.description || "平台输出"}」，再设置「${fieldIndex.get(initial)?.description || "此选项"}」。`;
    }
    const id=path.startsWith("platform:") ? path.slice(9) : platformFor(path);
    const section=path.startsWith("platform:") ? "parsers" : groupFor(path);
    if (section==="parsers") {
      keyword="";
      filter="all";
      expanded=platform(id)?id:"";
      if (expanded) chooseExample(expanded);
    }
    if (!sections[section]) return;
    switchSection(section);
    const target=$("field-"+path) || (id && $("row-"+id)) || (section==="test" && $("testLink"));
    if (target) {
      let parent=target;
      while (parent) {
        if (parent.tagName==="DETAILS") parent.open=true;
        parent=parent.parentElement;
      }
      target.classList.add("highlight");
      target.scrollIntoView({block:"center",behavior:"instant"});
      setTimeout(()=>target.classList.remove("highlight"),1800);
    }
    if (reason) notice(reason);
  }
  function searchEverything() {
    const query=$("search").value.trim().toLowerCase(), panel=$("matches");
    panel.hidden=!query;
    if (!query || !draft) return;
    const rows=[];
    for (const [key,[name]] of Object.entries(sections)) if (name.includes(query)) rows.push([key,name,"主菜单"]);
    for (const p of platforms) if (p.search.includes(query)) rows.push(["platform:"+p.id,p.name,"平台管理 · "+(enabled(p.id)?"已开启":"已关闭")]);
    for (const [path,field] of fieldIndex) {
      if (path.startsWith(customModePath) || path.startsWith("parsers.") || path===excludedPath || path===commentsPath) continue;
      const section=groupFor(path);
      const keys=[fieldTitle(field),field.description,path,field.hint,...field.labels||[],...field.options||[]].join(" ").toLowerCase();
      if (!keys.includes(query)) continue;
      const where=[sections[section][0],...field.parents.map(p=>fieldTitle(fieldIndex.get(p)))].join(" / ");
      rows.push([path,fieldTitle(field),where]);
    }
    for (const [target,keywords,title] of [
      ["test","测试链接 最近记录 调试日志 环境检查 ffmpeg","解析测试与环境检查"],
      ["parsers","收藏 批量设置 完整解析 精简解析 纯媒体 仅文本 自定义 解析方案","平台管理"],
      [modePath,"逐条发送 合并转发 按条件合并 发送方式","默认发送方式"],
    ]) if (keywords.includes(query)) rows.unshift([target,title,"快捷入口"]);
    panel.innerHTML=rows.map(([target,title,where])=>
      `<button type="button" data-jump="${escape(target)}"><strong>${escape(title)}</strong><small>${escape(where)}</small></button>`
    ).join("") || '<div class="empty">未找到匹配的设置</div>';
  }
  function readControl(el) {
    const path = el.dataset.key;
    const field = fieldIndex.get(path);
    let val = el.value;
    if (field.type === "bool") val = el.checked;
    if (field.type === "int" || field.type === "float") {
      val = el.value === "" ? null : el.valueAsNumber;
      const range = el.parentElement.querySelector("[data-slider]");
      if (range && val != null) range.value = val;
    }
    if (field.type === "list") {
      const lines = val.split(/\r?\n/).map(v => v.trim()).filter(Boolean);
      val = field.items?.type === "int" ? lines.map(v => /^\d+$/.test(v) ? Number(v) : v) : lines;
    }
    if (field.secret && !val.trim()) val = get(baseline, path);
    set(draft, path, val);
    if (path.startsWith(commentsPath+".")) $("presets").outerHTML=presetBar();
    refreshConditions();
    updateStatus();
  }
  function updateChoiceList(box) {
    const path = box.dataset.options;
    const selected = Array.from(box.querySelectorAll("input[data-list]:checked"), input => input.value);
    const original = get(baseline, path) || [];
    set(draft, path, [...new Set([...original, ...selected])].filter(v => selected.includes(v)));
    const count = box.querySelector(".choice-count");
    refreshConditions();
    if (count) count.textContent = `已选 ${selected.length} / ${fieldIndex.get(path).options.length}`;
    updateStatus();
  }
  function handleInput(event) {
    const el = event.target;
    if (el.id==="testLink") testText=el.value;
    else if (el.id==="recordQuery") { recordQuery=el.value; renderActivity(); }
    else if (el.id === "platformSearch") {
      keyword = el.value;
      renderRows();
    } else if (el.dataset.optionSearch) {
      const box = el.closest(".check-list");
      const q = el.value.trim().toLowerCase();
      box.querySelectorAll(".chip").forEach(c => c.hidden = !c.dataset.optionName.includes(q));
      box.querySelector(".empty").hidden = !!box.querySelector(".chip:not([hidden])");
    } else if (el.dataset.slider) {
      const number = $(el.dataset.slider);
      number.value = el.value;
      readControl(number);
    } else if (el.dataset.key && el.type !== "checkbox" && el.tagName !== "SELECT") {
      readControl(el);
    }
  }

  function handleChange(event) {
    if (pending || !draft) return;
    const el=event.target;
    const {toggle,output,delivery,hot,pick,list,key}=el.dataset;
    if (key) return readControl(el);
    if (list) return updateChoiceList(el.closest(".check-list"));
    if (el.id==="trialDownload") { trialDownload=el.checked; return; }
    if (el.id==="recordState") { recordState=el.value; renderActivity(); return; }
    if (el.id==="quickDebug") {
      draft.admin.debug=el.checked;
      if ($("admin.debug")) $("admin.debug").checked=el.checked;
      updateStatus();
      return;
    }
    if ("example" in el.dataset || "scene" in el.dataset) {
      const key="example" in el.dataset ? "example" : "scene";
      const host=el.closest("#sheetContent,#preview");
      if (key==="example") chooseExample(el.value);
      else scene=el.value;
      refreshPreview();
      host.querySelector(`[data-${key}]`)?.focus({preventScroll:true});
      return;
    }
    if (el.name==="sendMode" || el.id==="defaultMode") {
      set(draft,modePath,el.value);
      if (active==="parsers") refreshList("#defaultMode");
      else { refreshConditions(); updateStatus(); }
      return;
    }
    if (el.id==="filter") { filter=el.value; return renderRows(); }
    if (pick || el.id==="pickPage") {
      const ids=pick ? [pick] : matchedPlatforms().map(p=>p.id);
      for (const id of ids) {
        if (el.checked) picked.add(id);
        else picked.delete(id);
        $("row-"+id).querySelector("[data-pick]").checked=el.checked;
        $("row-"+id).classList.toggle("picked",el.checked);
      }
      return updateSelection();
    }
    const id=toggle||output||delivery||hot;
    if (!id) return;
    chooseExample(id);
    if (toggle) setEnabled(id,el.checked);
    if (output) editOutput(id,el.value);
    if (delivery) set(draft,customModePath+"."+id,el.value);
    if (hot) setComments(id,el.checked);
    refreshList(`[data-${toggle?"toggle":output?"output":delivery?"delivery":"hot"}="${id}"]`);
  }

  async function handleClick(event) {
    const target=event.target.closest("button");
    if (!event.target.closest(".global-search")) $("matches").hidden=true;
    if (!target || pending) return;
    const data=target.dataset, id=target.id;
    if (data.nav) return switchSection(data.nav);
    if (data.retention) {
      const field=$("parse_rate_limit.same_link.window_seconds");
      field.value=data.retention;
      return readControl(field);
    }
    if (data.jump) {
      if ($("sheet").open) closeSheet();
      return jumpTo(data.jump);
    }
    if ("close" in data) return closeSheet();
    if ("debugTimer" in data) return toggleDebug();
    if (data.preset) return applyProfile(data.preset);
    if (data.expand) {
      expanded=expanded===data.expand ? "" : data.expand;
      chooseExample(data.expand);
      refreshList(`[data-expand="${data.expand}"]`);
      if (expanded) {
        const row=$("row-"+expanded);
        const header=document.querySelector(".platform-toolbar");
        if (row.getBoundingClientRect().top<header.getBoundingClientRect().bottom ||
            row.getBoundingClientRect().top>window.innerHeight-190) row.scrollIntoView({block:"start"});
      }
      return;
    }
    if (data.star) {
      setMembership("favorites",data.star,!favorited(data.star));
      return refreshList(`[data-star="${data.star}"]`);
    }
    if (data.help) {
      const field=fieldIndex.get(data.help);
      return sheet("help",fieldTitle(field),`<p>${escape(field.hint)}</p>`);
    }
    if (data.revert!==undefined) {
      changeRows()[Number(data.revert)].undo();
      renderView();
      return showChanges();
    }
    if (id==="status") return showChanges();
    if (id==="saveSheet") { closeSheet(); return save(); }
    if (id==="peek") return sheet("preview","消息预览",previewMarkup());
    if (id==="batch") return openBatch();
    if (id==="batchApply") return applyBatch();
    if (id==="customApply") return applyCustom();
    if (id==="clearPicked") { picked.clear(); return renderRows(); }
    if (id==="runTest") return runTest();
    if (id==="runCheck") return runCheck();
    if (id==="refreshLog") return pollActivity();
    if (data.clearFilter!==undefined) { keyword=""; filter="all"; renderPlatforms(); }
    else if (data.secret) {
      const path = data.secret;
      const clearing = get(draft, path)?.clear;
      if (!clearing && !await confirmAction("清空已配置的凭据", "保存后将删除原值。保存前可以取消清空。", "标记清空")) return;
      set(draft, path, clearing ? get(baseline, path) : { clear: true });
      target.closest(".control").innerHTML = renderSecret(fieldIndex.get(path));
      updateStatus();
    } else if (data.check) {
      const box = target.closest(".check-list");
      box.querySelectorAll(".chip:not([hidden]) input").forEach(el => el.checked = data.check === "all");
      updateChoiceList(box);
    } else if (data.dismiss !== undefined) notice();
    else if (target.id === "openMenu") openMenu(true);
    else if (["closeMenu", "shade"].includes(target.id)) openMenu(false);
    else if (target.id === "applyReload") {
      if (stale) return $("reload").click();
      await save(true);
    }
    else if (target.id === "save") await save();
    else if (target.id === "undo") {
      if (await confirmAction("撤销修改", "将恢复最近读取的配置，所有未保存的修改都会丢失。", "撤销修改")) {
        draft = structuredClone(baseline);
        renderView();
        notice();
      }
    } else if (target.id === "reload") {
      if (changes.length && !await confirmAction("重新读取配置", "重新读取会丢弃当前未保存的修改。", "重新读取")) return;
      openMenu(false);
      await load();
    }
  }
  function valueError(field, value) {
    const { min, max } = field.slider || field;
    if (["int", "float"].includes(field.type)) {
      if (!Number.isFinite(value) || (field.type === "int" && !Number.isSafeInteger(value))) {
        return field.type === "int" ? "请填写整数" : "请填写数字";
      }
      if (value < min || value > max) return max == null ? `不能小于 ${min}` : `请填写 ${min} 到 ${max} 之间的数值`;
    }
    if (field.type === "list" && field.items?.type === "int") {
      if (value.some(v => !Number.isSafeInteger(v) || v < 1)) return "每行填写一个正整数";
      if (value.length > field.maxItems) return `最多填写 ${field.maxItems} 项`;
    }
    return "";
  }
  function unwrap(raw) {
    if (raw?.status === "error" || raw?.success === false) throw new Error(raw.message || "接口请求失败");
    return raw?.data && !raw.schema && !raw.ok ? raw.data : raw;
  }
  function busy(value) {
    pending = value;
    if (value) stopActivity();
    else if (canPoll()) pollActivity();
    $("view").inert = value;
    $("preview").inert = value;
    tickDebug();
    $("reload").disabled = value;
    $("search").disabled = value;
    updateStatus();
  }
  async function readSettings() {
    const data = unwrap(await bridge.apiGet("settings", {}));
    if (!data?.schema?.parsers?.items?.favorites || !data?.config?.message?.hot_comments?.overrides || !data?.config?.message?.retry || !data.revision) throw new Error("面板与插件版本不一致，请重载插件并重新打开面板。");
    schema = data.schema;
    baseline = data.config;
    providers = data.providers || [];
    revision = data.revision;
    stale = false;
    reloadRequired = data.reload_required === true;
    preview = data.preview === true;
    draft = structuredClone(baseline);
    fieldIndex.clear();
    indexFields(schema);
    const list = fieldIndex.get("parsers.text_platforms");
    const videos = fieldIndex.get("parsers.video_without_text").options;
    const aliases = { bilibili: "b站 b 站 哔哩哔哩 b23", xiaohongshu: "小红书 xhs rednote", twitter: "推特", youtube: "油管", wechat: "公众号 微信视频号", netease: "网易云" };
    platforms = list.options.map((id, index) => {
      const name = list.labels?.[index] || id;
      return { id, name, index, comments: fieldIndex.get(excludedPath).options.includes(id), video: videos.includes(id), search: [id, name, aliases[id]].join(" ").toLowerCase() };
    });
    setDebug(data.debug);
    records=preview && data.activity ? data.activity.history : [];
    chats=preview && data.activity ? data.activity.chats : [];
    checks=[]; job=null; lastTest="";
    expandedRecords.clear();
    picked.clear();
    renderView();
  }

  async function save(reloadOnly=false) {
    if (pending || stale || (reloadOnly ? changes.length || !reloadRequired : !changes.length)) return;
    const patch = {};
    for (const path of changes) {
      const value = get(draft, path);
      const field = fieldIndex.get(path);
      const error = valueError(field, value);
      if (error) {
        jumpTo(path);
        const condition = dependency(field);
        const hint = condition ? `，请先检查「${fieldIndex.get(condition.target).description}」` : "";
        notice(`「${field.description}」${error}${hint}。`, "error");
        if (!condition) $(path)?.focus();
        return;
      }
      set(patch, path, value);
    }
    const conflict = commandConflict();
    if (!reloadOnly && conflict) {
      jumpTo(conflict);
      return notice("补发关键词与其他指令重复，请更换或留空关闭。","error");
    }
    const warnings = reloadOnly ? [] : risks().map(([text])=>text);
    if (job) warnings.push("保存后重载会终止正在进行的测试。");
    if (until>Date.now()) warnings.push("重载会结束临时调试。");
    if (warnings.length && !await confirmAction(reloadOnly?"确认重载插件":"确认保存当前配置", warnings.join(" "), reloadOnly?"继续重载":"继续保存")) return;
    notice();
    busy(true);
    try {
      const result = unwrap(await bridge.apiPost("settings/save", { config: patch, revision, ...(reloadOnly ? {reload_only:true} : {}) }));
      if (!result?.ok) throw new Error(result?.message || "保存失败，请检查 AstrBot 日志。");
      revision = result.revision || revision;
      reloadRequired = result.reloaded === false;
      // 先在本地移除已提交的明文，即使重载后接口暂时不可用也不保留凭据。
      for (const path of changes) {
        if (fieldIndex.get(path).secret) set(draft, path, { configured: !get(draft, path)?.clear });
      }
      baseline = structuredClone(draft);
      renderView();
      try {
        await readSettings();
      } catch {
        notice("配置已写入，但暂时无法重新读取。请检查插件状态后重新读取配置。", "warning");
        return;
      }
      if (preview) notice("已保存到当前预览，未修改 AstrBot。", "success");
      else if (result.unchanged) notice("配置与已保存的内容相同。", "success");
      else if (result.reloaded && !reloadRequired) notice("配置已保存，媒体解析中枢已重载。", "success");
      else notice("配置已保存。请在 AstrBot 插件管理中重载「媒体解析中枢」使设置生效。", "warning");
    } catch (error) {
      notice(error.message || "保存失败，草稿已保留。", "error","reload","重新读取");
    } finally {
      busy(false);
    }
  }

  function setTheme(ctx) {
    if (typeof ctx?.isDark === "boolean") document.documentElement.dataset.theme = ctx.isDark ? "dark" : "light";
  }
  async function load() {
    busy(true);
    notice();
    $("view").setAttribute("aria-busy", "true");
    try {
      if (!bridge?.apiGet) throw new Error("请在 AstrBot 管理面板中打开「媒体解析中枢」。");
      setTheme(await bridge.ready?.() || bridge.getContext?.());
      await readSettings();
    } catch (error) {
      if (!draft) {
        $("status").textContent = "未连接";
        $("view").innerHTML = '<div class="card empty">无法读取设置，请检查插件状态并重新读取配置。</div>';
      }
      notice(error.message || "无法读取配置", "error");
    } finally {
      $("view").setAttribute("aria-busy", "false");
      busy(false);
    }
  }

  document.querySelectorAll("[data-icon]").forEach(node => node.innerHTML = icon(node.dataset.icon));
  document.addEventListener("click", handleClick);
  $("view").addEventListener("input", handleInput);
  document.addEventListener("change", handleChange);
  document.addEventListener("visibilitychange", () => {
    stopActivity();
    if (canPoll()) pollActivity();
  });
  setInterval(tickDebug,1000);
  $("search").addEventListener("input", searchEverything);
  $("search").addEventListener("focus", searchEverything);
  document.addEventListener("keydown", event => {
    if ($("confirm").open || $("sheet").open || event.isComposing) return;
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") {
      event.preventDefault();
      save();
    } else if (event.key === "Escape") {
      if (!$("matches").hidden) $("matches").hidden = true;
      else if (document.body.classList.contains("drawer")) openMenu(false);
      else if (expanded && active==="parsers") { expanded=""; renderRows(); }
    } else if (event.key === "/" && !event.target.matches("input, textarea, select")) {
      event.preventDefault();
      openMenu(true);
      $("search").focus();
    } else if (event.key === "Enter" && event.target === $("search") && !$("matches").hidden) {
      $("matches").querySelector("button")?.click();
    }
  });
  window.addEventListener("beforeunload", event => {
    if (changes.length && !pending) {
      event.preventDefault();
      event.returnValue = "";
    }
  });
  window.matchMedia("(max-width: 940px)").addEventListener("change", () => openMenu(false));
  openMenu(false);
  bridge?.onContext?.(setTheme);
  load();
})();
