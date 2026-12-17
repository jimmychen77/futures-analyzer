/* 在主界面导航栏注入“技术分析”入口（独立页面，不影响现有页签逻辑）。
 * views.js 在加载时已绑定现有 .tab 的点击事件；本按钮后插入且不带 data-view，
 * 因此不会被它的页签切换逻辑接管，点击直接跳转 /analysis。
 */
(function () {
  "use strict";

  function addEntry() {
    var nav = document.querySelector("nav.tabs");
    if (!nav || document.getElementById("tabAnalysis")) return;

    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "tab";
    btn.id = "tabAnalysis";
    btn.textContent = "技术分析";
    btn.title = "独立技术分析模块（新页面）";
    btn.addEventListener("click", function (ev) {
      ev.preventDefault();
      ev.stopPropagation();
      window.location.href = "/analysis";
    });
    nav.appendChild(btn);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", addEntry);
  } else {
    addEntry();
  }
})();
