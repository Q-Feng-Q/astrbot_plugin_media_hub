/* 媒体解析中枢。表单和平台列表操作同一份配置草稿。 */
(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const escape = value => String(value ?? "").replace(/[&<>"']/g, c => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  })[c]);
  const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;
  const navGroups = [
    ["解析与发送", ["parsers", "message", "trigger", "translation"]],
    ["访问控制", ["permissions", "parse_rate_limit"]],
    ["平台增强", ["bilibili_enhanced", "wechat", "steam", "pixiv"]],
    ["系统设置", ["download", "proxy", "media_relay", "admin"]],
  ];
  const sections = {
    parsers: ["平台解析", "grid"],
    message: ["消息输出", "message", "选择正文、卡片和媒体的展示方式。平台开关与发送方式在「平台解析」中调整。"],
    trigger: ["触发方式", "trigger", "设置什么时候解析链接，以及引用消息时使用的关键词。"],
    translation: ["翻译与总结", "ai", "翻译和总结可以单独启用，两者共用下方的模型提供商。"],
    permissions: ["权限控制", "shield", "按用户和群组控制解析权限。名单中的 ID 每行填写一个。"],
    parse_rate_limit: ["频率限制", "gauge", "分别限制重复链接和同一用户的请求次数。次数或时间窗填 0 即关闭该限制。"],
    bilibili_enhanced: ["B 站", "tv", "设置登录信息、画质上限和管理员协助登录。"],
    wechat: ["微信", "chat", "用于需要登录信息的微信分享内容。"],
    steam: ["Steam", "game", "选择解析 Steam 游戏详情页的数据来源。"],
    pixiv: ["Pixiv", "picture", "管理 Pixiv 登录信息。"],
    download: ["下载与缓存", "download", "限制文件大小和时长，管理并发下载和共享缓存。"],
    proxy: ["网络代理", "globe", "指定需要使用代理的请求，未选中的用途保持直连。"],
    media_relay: ["媒体中转", "relay", "让协议端通过临时链接取得媒体文件。"],
    admin: ["管理与调试", "tune", "开启调试并保存后，再发一次分享链接。在 AstrBot 日志中搜索「媒体解析中枢」或消息标记里的编号。"],
  };
  const channelFor = { bilibili_enhanced: "bilibili", wechat: "wechat", steam: "steam", pixiv: "pixiv" };
  const modePath = "message.packing.mode";
  const thresholdsPath = "message.packing.thresholds";
  const customModePath = "message.packing.platform_modes";
  const fieldIndex = new Map();
  let schema, baseline, draft, providers, revision, platforms;
  let active = "parsers", filter = "all", keyword = "", pending = false;
  let changes = [], preview = false;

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
  function visibleField(path) {
    return !dependency(fieldIndex.get(path));
  }
  function isCustom(path) {
    return path === "parsers" || path.startsWith("parsers.") || path === modePath ||
      path.startsWith(thresholdsPath) || path.startsWith(customModePath);
  }
  function updateStatus() {
    if (!draft) return;
    changes = [];
    for (const [path, f] of fieldIndex) {
      if (f.type !== "object" && JSON.stringify(get(baseline, path)) !== JSON.stringify(get(draft, path))) changes.push(path);
    }
    const dirty = changes.length > 0;
    $("save").disabled = pending || !dirty;
    $("undo").disabled = pending || !dirty;
    $("saveLabel").textContent = pending ? "处理中…" : preview ? "保存预览" : "保存并应用";
    $("status").className = dirty ? "changed" : "";
    $("status").textContent = pending ? "" : dirty ? "有未保存的修改" : preview ? "本地预览" : "已同步";
    const affected = new Set(changes.map(path => isCustom(path) ? "parsers" : path.split(".")[0]));
    document.querySelectorAll("[data-nav]").forEach(el => el.classList.toggle("modified", affected.has(el.dataset.nav)));
    document.querySelectorAll("[data-field]").forEach(el => el.classList.toggle("modified", changes.includes(el.dataset.field)));
  }
  function notice(text = "", kind = "info") {
    $("notice").hidden = !text;
    $("notice").className = "notice " + kind;
    $("notice").innerHTML = text ? `${icon(kind === "success" ? "check" : "info")}<span>${escape(text)}</span>
      <button class="icon-button" data-dismiss aria-label="关闭提示">${icon("close", 16)}</button>` : "";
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
  function renderNav() {
    $("nav").innerHTML = navGroups.map(([heading, keys]) => `
      <div class="nav-group"><h3>${heading}</h3>
      ${keys.filter(k => schema[k]).map(k => `<button type="button" data-nav="${k}" ${active === k ? 'aria-current="page"' : ""}>
        ${icon(sections[k][1])}<span>${sections[k][0]}</span></button>`).join("")}</div>`).join("");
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
  function refreshOutputSummary() {
    const items = platforms.filter(({ id }) => enabled(id));
    const { media_display: media, text_metadata: text, hot_comments: hot } = draft.message;
    const full = items.filter(({ id }) => outputOf(id) === "both").length;
    const withText = items.filter(({ id }) => outputKey("text_platforms", id));
    const commentPlatforms = fieldIndex.get("message.hot_comments.excluded").options;
    const canComment = withText.some(({ id }) => commentPlatforms.includes(id) && !hot.excluded?.includes(id));
    const video = media.video_cover_only ? "仅视频封面" : media.video_send_mode === "文件" ? "逐条发视频文件" : "逐条发可播放视频";
    const fields = withText.length && text.fields?.includes("body") ? "含正文" : "隐藏正文";
    const comments = canComment && hot.count > 0 ? `最多 ${hot.count} 条热评` : "不发热评";
    const hasVideo = items.some(({ id, video }) => video && outputKey("media_platforms", id));
    $("outputSummary").textContent = items.length ?
      [`${full}/${items.length} 个已开启平台同时发文本和媒体`, fields, comments, hasVideo && video].filter(Boolean).join(" · ") :
      "请先开启需要解析的平台";
    $("fullOutput").disabled = !items.length;
  }
  async function restoreFullOutput() {
    const items = platforms.filter(({ id }) => enabled(id));
    if (!items.length) return;
    const count = fieldIndex.get("message.hot_comments.count").default;
    if (!await confirmAction("恢复完整输出", `所有已开启的 ${items.length} 个平台将恢复文本和媒体，显示全部正文字段及可用热评（至少配置 ${count} 条）。逐条发送优先使用视频和音频文件，同时恢复正文配图与图集音乐。已关闭的平台保持关闭，发送方式和 AI 设置不变。`, "应用到草稿")) return;
    for (const item of items) setOutput(item.id, "both");
    const { media_display: media, text_metadata: text, hot_comments: hot } = draft.message;
    text.fields = [...fieldIndex.get("message.text_metadata.fields").options];
    text.share_cover = true;
    hot.excluded = (hot.excluded || []).filter(id => !enabled(id));
    hot.count = Math.max(Number(hot.count) || 0, count);
    Object.assign(media, { video_cover_only: false, video_send_mode: "文件", audio_send_mode: "文件",
      interleave_images: true, send_douyin_music: true });
    renderView();
    notice(changes.length ? "已恢复完整输出，保存后生效。" : "当前已是完整输出。", "success");
  }
  function modeOf(id) {
    return get(draft, `${customModePath}.${id}`) || "跟随全局";
  }
  function globalMode() {
    return fieldIndex.get(modePath).options.indexOf(get(draft, modePath));
  }
  function matchedPlatforms() {
    const query = keyword.trim().toLowerCase();
    return platforms.filter(({ id, search }) => search.includes(query) && (
      filter === "all" || filter === "on" && enabled(id) || filter === "off" && !enabled(id)
      || filter === "custom" && modeOf(id) !== "跟随全局"
    ));
  }
  function logo(item) {
    const palette = ["#3577dc", "#6856bb", "#0c997c", "#2b83a3", "#c57a17", "#4364ad"];
    const [color, mark] = platformIcons[item.id] || [palette[item.index % palette.length], item.name[0]];
    return `<span aria-hidden="true" class="platform-logo" style="--logo:${color}">${symbols[mark] ? icon(mark, 21) : escape(mark)}</span>`;
  }
  function platformRow(item) {
    const { id, name, video } = item;
    const on = enabled(id);
    const mode = modeOf(id);
    const outputs = video ? ["both", "text", "media", "video"] : ["both", "text", "media"];
    const modes = fieldIndex.get(`${customModePath}.${id}`).options;
    const labels = modes.map(opt => opt === "跟随全局" ? `跟随全局 · ${["逐条", "合并", "按条件"][globalMode()]}` : opt);
    const customized = mode !== "跟随全局";
    return `<div class="platform-row ${on ? "" : "off"}" id="row-${id}" role="row">
      <div class="platform-name" role="cell">${logo(item)}<strong>${escape(name)}</strong></div>
      <div class="platform-switch" role="cell">${toggle("switch-" + id, on, name + "解析", `data-toggle="${id}"`)}
        <span>${on ? "开启" : "关闭"}</span></div>
      <div role="cell" class="output"><span class="compact-label">输出内容</span>
        ${choice(outputs, outputs.map(o => outputLabels[o]), outputOf(id) || "both",
          `aria-label="${escape(name)}输出内容" data-output="${id}" ${on ? "" : "disabled"}`)}</div>
      <div role="cell" class="delivery ${customized ? "custom" : ""}"><span class="compact-label">发送方式</span>
        ${choice(modes, labels, mode, `aria-label="${escape(name)}发送方式" data-delivery="${id}" ${on ? "" : "disabled"}`)}</div>
    </div>`;
  }
  function renderPlatforms() {
    const modes = fieldIndex.get(modePath).options;
    $("view").innerHTML = `
      <section class="card send-card" id="defaultMode">
        <div class="card-title"><h2>默认发送方式</h2>
          <button class="link" type="button" data-jump="message.media_display">媒体格式设置${icon("right", 15)}</button></div>
        <div class="modes" role="radiogroup" aria-label="默认发送方式">
          ${modes.map((v, i) => `<label class="mode">
            <input type="radio" name="sendMode" value="${escape(v)}" ${globalMode() === i ? "checked" : ""}>
            <span class="mode-body"><span class="mode-icon">${icon(modeIcons[i], 22)}</span>
            <span><strong>${modeLabels[i]}</strong><small>${modeDescriptions[i]}</small></span><i></i></span>
          </label>`).join("")}
        </div>
        <div id="conditions" ${globalMode() === 2 ? "" : "hidden"}>
          <div class="thresholds">${["image_count", "video_count", "node_count"].map(k => {
            const field = fieldIndex.get(`${thresholdsPath}.${k}`);
            return `<label>${field.description} ≥ ${numeric(field)}</label>`;
          }).join("")}</div>
          <p id="thresholdHint"></p>
        </div>
        <div class="output-summary">
          <span id="outputSummary"></span>
          <button type="button" class="link" id="fullOutput">${icon("refresh", 15)}恢复完整输出</button>
        </div>
        <div class="mode-hint">${icon("info", 16)}<span>OneBot v11 合并时嵌入可播放视频，音频和大视频单独发送。其他适配器逐条发送。</span>
          <button type="button" class="link" data-jump="admin.debug">${draft.admin.debug ? "调试已开启" : "排查未响应"}${icon("right", 14)}</button>
        </div>
      </section>
      <section class="card platform-card">
        <div class="platform-toolbar">
          <div class="card-title"><h2>解析平台</h2><span id="enabledCount" class="badge"></span></div>
          <div class="tools">
            <label class="search-box">${icon("search", 17)}<input id="platformSearch" type="search" value="${escape(keyword)}"
              placeholder="搜索平台" aria-label="搜索平台" autocomplete="off"></label>
            ${choice(["all", "on", "off", "custom"], ["全部平台", "已开启", "已关闭", "独立设置"], filter, 'id="filter" aria-label="筛选平台"')}
            <details id="bulk"><summary class="button">${icon("tune", 16)}批量设置${icon("down", 14)}</summary>
              <div class="menu"><small id="bulkCount"></small>
              ${["开启解析", "关闭解析", "跟随全局", "逐条发送", "合并转发"].map((action, i) =>
                `${i === 2 ? "<hr>" : ""}<button type="button" data-bulk="${action}">${action}</button>`).join("")}</div>
            </details>
          </div>
        </div>
        <div id="noPlatforms" class="warning" hidden>所有平台均已关闭，保存后将停止解析新链接。</div>
        <div role="table" aria-label="解析平台配置">
          <div class="platform-head" role="row">
            <span role="columnheader">平台</span><span role="columnheader">解析开关</span>
            <span role="columnheader">输出内容</span><span role="columnheader">发送方式</span>
          </div>
          <div role="rowgroup" id="platformRows"></div>
        </div>
        <div class="platform-foot" id="platformFoot"></div>
      </section>`;
    renderRows();
    updateThresholdHint();
  }
  function renderRows() {
    const items = matchedPlatforms();
    const on = platforms.filter(item => enabled(item.id)).length;
    $("enabledCount").textContent = `已开启 ${on} / ${platforms.length}`;
    refreshOutputSummary();
    $("noPlatforms").hidden = on !== 0;
    $("bulkCount").textContent = `应用于筛选出的 ${items.length} 个平台`;
    $("bulk").querySelectorAll("button").forEach(el => el.disabled = !items.length);
    $("platformRows").innerHTML = items.map(platformRow).join("") ||
      '<div class="empty">没有匹配的平台<button class="link" type="button" data-clear-filter>清除筛选</button></div>';
    $("platformFoot").textContent = `显示 ${items.length} 个平台。关闭平台会保留输出内容和发送偏好。`;
  }
  function updateThresholdHint() {
    const enabled = Object.values(get(draft, thresholdsPath)).some(n => n > 0);
    $("thresholdHint").textContent = enabled ? "满足任一条件即合并，填 0 可停用该条件。节点数包括文本、图片和视频。" :
      "全部条件均已停用，跟随全局的平台将逐条发送。";
    $("thresholdHint").classList.toggle("warn", !enabled);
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

  function fieldTitle(field) {
    return field.description.replace(/^(发送行为|附加内容|导出行为)：/, "");
  }
  function renderField(field) {
    const { path, type, hint } = field;
    const choices = type === "list" && field.options;
    const cls = choices ? "wide" : type === "bool" ? "binary" : "";
    return `<div class="field ${cls}" data-field="${path}" id="field-${path}" ${visibleField(path) ? "" : "hidden"}>
      <div class="field-label"><label ${choices ? "" : `for="${path}"`}>${escape(fieldTitle(field))}</label>
        ${hint ? `<p>${escape(hint)}</p>` : ""}</div>
      <div class="control">${renderControl(field)}</div></div>`;
  }
  function groupTitle(field) {
    if (field.path === "message.packing") return "合并转发细节";
    return fieldTitle(field);
  }
  function renderGroup(path, depth = 0) {
    const group = fieldIndex.get(path);
    const entries = Object.keys(group.items).map(k => fieldIndex.get(`${path}.${k}`)).filter(f => f && !isCustom(f.path));
    const fields = entries.filter(f => f.type !== "object");
    const groups = entries.filter(f => f.type === "object");
    const own = fields.map(renderField).join("");
    const nested = groups.map(f => renderGroup(f.path, depth + 1)).join("");
    const heading = depth === 0 ? "基本设置" : groupTitle(group);
    const title = depth || groups.length ? `<h2>${escape(heading)}</h2>` : "";
    const hint = depth && group.hint && path !== "message.packing" ? `<p class="group-hint">${escape(group.hint)}</p>` : "";
    if (!depth) {
      return `${fields.length ? `<section class="card group">${title}${own}</section>` : ""}${nested}`;
    }
    return `<section class="${depth === 1 ? "card group" : "subgroup"}" id="field-${path}"
      data-group="${path}" ${visibleField(path) ? "" : "hidden"}>${title}${hint}${own}${nested}</section>`;
  }
  function refreshConditions() {
    for (const el of $("view").querySelectorAll("[data-field], [data-group]")) {
      el.hidden = !visibleField(el.dataset.field || el.dataset.group);
    }
  }
  function renderView() {
    $("title").textContent = sections[active][0];
    renderNav();
    if (active === "parsers") {
      renderPlatforms();
    } else {
      const channel = channelFor[active];
      const paused = channel && !enabled(channel);
      $("view").innerHTML = `<div class="intro">${escape(sections[active][2])}</div>
        ${paused ? `<div class="notice info">${icon("info")}<span>此平台已关闭，开启解析后以下设置才会生效。</span>
          <button type="button" class="link" data-jump="platform:${channel}">前往开启</button></div>` : ""}
        ${active === "message" ? '<button class="link shortcut" type="button" data-jump="message.packing.mode">调整默认发送方式 →</button>' : ""}
        ${renderGroup(active)}
        ${active === "admin" ? `<section class="card trace-guide">
          <h2>调试消息示例</h2>
          <p>【媒体解析中枢】#a13f02 开始</p>
          <small>正文、评论和媒体在两条标记之间发送。</small>
          <p>【媒体解析中枢】#a13f02 结束 · 解析成功 1/1，已发送结果 · 2.30 秒</p>
          <small>没有开始日志时，检查 AstrBot 是否收到这条消息、当前会话是否启用插件。只有开始日志时，按编号查看最后完成的步骤。</small>
        </section>` : ""}`;
    }
    updateStatus();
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
    const isPlatform = path.startsWith("platform:");
    const id = isPlatform ? path.slice(9) : "";
    if (isPlatform) {
      filter = "all";
      keyword = "";
    }
    switchSection(isPlatform || isCustom(path) ? "parsers" : path.split(".")[0]);
    let anchor = isPlatform ? "row-" + id : "field-" + path;
    if (!isPlatform) {
      const field = fieldIndex.get(path);
      const condition = field && dependency(field);
      if (condition) {
        const parent = fieldIndex.get(condition.target);
        const action = typeof condition.value === "boolean" ? `${condition.value ? "开启" : "关闭"}「${parent.description}」` :
          `将「${parent.description}」设为「${condition.value}」`;
        notice(`请先${action}，再调整「${field.description}」。`);
        path = condition.target;
        anchor = "field-" + path;
      }
      if (isCustom(path)) anchor = path === modePath || path.startsWith(thresholdsPath) ? "defaultMode" : "platformRows";
    }
    const target = $(anchor);
    if (target) {
      target.classList.add("highlight");
      target.scrollIntoView({ block: "center", behavior: "instant" });
      setTimeout(() => target.classList.remove("highlight"), 1800);
    }
  }

  function searchEverything() {
    const query = $("search").value.trim().toLowerCase();
    const panel = $("matches");
    panel.hidden = !query;
    if (!query || !draft) return;
    const rows = [];
    if ("完整输出 恢复完整输出".includes(query)) rows.push(["section:parsers", "恢复完整输出", "平台解析 · 默认发送方式"]);
    for (const item of platforms) {
      if (item.search.includes(query)) rows.push([`platform:${item.id}`, item.name, "平台解析 · " + (enabled(item.id) ? "已开启" : "已关闭")]);
    }
    for (const [path, field] of fieldIndex) {
      if (path.startsWith(customModePath) || path.startsWith("parsers.")) continue;
      const root = isCustom(path) ? "parsers" : field.root;
      const label = sections[root][0];
      const group = field.parents.slice(1).map(k => groupTitle(fieldIndex.get(k)));
      const keys = [field.description, path, field.hint, ...field.labels || [], ...field.options || []].join(" ").toLowerCase();
      if (!keys.includes(query) && !(field.path === root && label.toLowerCase().includes(query))) continue;
      const target = field.path === root ? "section:" + root : path;
      const location = [label, ...group].join(" / ") + (dependency(field) ? " · 有前置条件" : "");
      rows.push([target, fieldTitle(field), location]);
    }
    if ("逐条发送 合并转发 按条件合并 发送方式 解析开关 输出内容".includes(query) &&
        !rows.some(([path]) => path === modePath)) rows.unshift([modePath, "默认发送方式", "平台解析"]);
    panel.innerHTML = rows.map(([target, title, subtitle]) =>
      `<button type="button" data-jump="${target}"><strong>${escape(title)}</strong><small>${escape(subtitle)}</small></button>`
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
    if (path.startsWith(thresholdsPath)) updateThresholdHint();
    if (!isCustom(path) && (field.type === "bool" || field.options)) refreshConditions();
    updateStatus();
  }
  function updateChoiceList(box) {
    const path = box.dataset.options;
    const selected = Array.from(box.querySelectorAll("input[data-list]:checked"), input => input.value);
    const original = get(baseline, path) || [];
    set(draft, path, [...new Set([...original, ...selected])].filter(v => selected.includes(v)));
    const count = box.querySelector(".choice-count");
    if (count) count.textContent = `已选 ${selected.length} / ${fieldIndex.get(path).options.length}`;
    updateStatus();
  }
  function handleInput(event) {
    const el = event.target;
    if (el.id === "platformSearch") {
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
    const el = event.target;
    const { toggle, output, delivery, list, key } = el.dataset;
    if (key) return readControl(el);
    if (list) return updateChoiceList(el.closest(".check-list"));
    if (el.name === "sendMode") {
      set(draft, modePath, el.value);
      $("conditions").hidden = globalMode() !== 2;
      updateThresholdHint();
    } else if (el.id === "filter") {
      filter = el.value;
    } else if (toggle) {
      setEnabled(toggle, el.checked);
    } else if (output) {
      setOutput(output, el.value);
    } else if (delivery) {
      set(draft, `${customModePath}.${delivery}`, el.value);
    } else return;
    if (toggle || output || delivery) {
      const attribute = toggle ? "toggle" : output ? "output" : "delivery";
      const id = toggle || output || delivery;
      renderRows();
      const target = document.querySelector(`[data-${attribute}="${id}"]`);
      (target || $("filter")).focus({ preventScroll: true });
    } else renderRows();
    updateStatus();
  }

  async function handleClick(event) {
    const target = event.target.closest("button");
    if (!event.target.closest("#bulk") && $("bulk")) $("bulk").open = false;
    if (!event.target.closest(".global-search")) $("matches").hidden = true;
    if (!target || pending) return;
    const data = target.dataset;
    if (target.id === "fullOutput") await restoreFullOutput();
    else if (data.nav) switchSection(data.nav);
    else if (data.jump) {
      if (data.jump.startsWith("section:")) switchSection(data.jump.slice(8));
      else jumpTo(data.jump);
    } else if (data.bulk) {
      const items = matchedPlatforms();
      $("bulk").open = false;
      if (!items.length) return;
      const action = data.bulk;
      if (items.length > 1 && !await confirmAction(`批量${action}`,
        `此操作将修改当前筛选出的 ${items.length} 个平台。保存后生效。`, "应用到草稿")) return;
      for (const item of items) {
        if (action === "开启解析" || action === "关闭解析") setEnabled(item.id, action === "开启解析");
        else set(draft, `${customModePath}.${item.id}`, action);
      }
      renderRows();
      updateStatus();
      notice(`已为 ${items.length} 个平台设置「${action}」，保存后生效。`);
    } else if (data.clearFilter !== undefined) {
      keyword = "";
      filter = "all";
      renderPlatforms();
    } else if (data.secret) {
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
    $("view").inert = value;
    $("reload").disabled = value;
    $("search").disabled = value;
    updateStatus();
  }
  async function readSettings() {
    const data = unwrap(await bridge.apiGet("settings", {}));
    if (!data?.schema?.parsers || !data.config || !data.revision) throw new Error("面板与插件版本不一致，请重载插件并重新打开面板。");
    schema = data.schema;
    baseline = data.config;
    providers = data.providers || [];
    revision = data.revision;
    preview = data.preview === true;
    draft = structuredClone(baseline);
    fieldIndex.clear();
    indexFields(schema);
    const list = fieldIndex.get("parsers.text_platforms");
    const videos = fieldIndex.get("parsers.video_without_text").options;
    const aliases = { bilibili: "b站 b 站 哔哩哔哩 b23", xiaohongshu: "小红书 xhs rednote", twitter: "推特", youtube: "油管", wechat: "公众号 微信视频号", netease: "网易云" };
    platforms = list.options.map((id, index) => {
      const name = list.labels?.[index] || id;
      return { id, name, index, video: videos.includes(id), search: [id, name, aliases[id]].join(" ").toLowerCase() };
    });
    renderView();
  }

  async function save() {
    if (pending || !changes.length) return;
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
    const warnings = [];
    if (!platforms.some(p => enabled(p.id))) warnings.push("全部平台已关闭，将停止解析新链接。");
    if (!draft.trigger.auto_parse && !draft.trigger.keywords?.length) warnings.push("自动解析已关闭，且没有手动触发关键词。");
    if (draft.permissions.whitelist.enable && !draft.permissions.whitelist.user?.length && !draft.permissions.whitelist.group?.length)
      warnings.push("白名单已开启，名单内没有用户或群组。");
    if (warnings.length && !await confirmAction("确认保存当前配置", warnings.join(" "), "继续保存")) return;
    notice();
    busy(true);
    try {
      const result = unwrap(await bridge.apiPost("settings/save", { config: patch, revision }));
      if (!result?.ok) throw new Error(result?.message || "保存失败，请检查 AstrBot 日志。");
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
      else if (result.reloaded) notice("配置已保存，媒体解析中枢已重载。", "success");
      else notice("配置已保存。请在 AstrBot 插件管理中重载「媒体解析中枢」使设置生效。", "warning");
    } catch (error) {
      notice(error.message || "保存失败，草稿已保留。", "error");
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
  $("view").addEventListener("change", handleChange);
  $("search").addEventListener("input", searchEverything);
  $("search").addEventListener("focus", searchEverything);
  document.addEventListener("keydown", event => {
    if ($("confirm").open || event.isComposing) return;
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") {
      event.preventDefault();
      save();
    } else if (event.key === "Escape") {
      if (!$("matches").hidden) $("matches").hidden = true;
      else if (document.body.classList.contains("drawer")) openMenu(false);
      else if ($("bulk")) $("bulk").open = false;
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
