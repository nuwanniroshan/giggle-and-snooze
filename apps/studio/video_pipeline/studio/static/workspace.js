(function () {
  "use strict";

  var app = document.querySelector(".desktop-app");
  if (!app) return;
  var bookMain = app.querySelector(".book-main");
  var workspaceHeading = app.querySelector(".workspace-head h1");
  var defaultWorkspaceTitle = workspaceHeading ? workspaceHeading.textContent : "";
  var defaultCurrentLinks = Array.prototype.slice.call(
    document.querySelectorAll('.stage-nav a[aria-current="page"]')
  );

  function focusBookStage() {
    if (!bookMain) return;
    var match = window.location.hash.match(/^#(stage-[a-z-]+)$/);
    var selected = match ? bookMain.querySelector("#" + match[1]) : null;
    if (!selected || !selected.closest(".rail")) {
      bookMain.classList.remove("is-stage-focused", "is-publish-focused");
      bookMain.querySelectorAll(".rail > li").forEach(function (item) {
        item.classList.remove("is-workspace-hidden", "is-workspace-selected");
      });
      if (workspaceHeading) workspaceHeading.textContent = defaultWorkspaceTitle;
      document.querySelectorAll(".stage-nav li").forEach(function (item) {
        item.classList.remove("is-view");
        var link = item.querySelector("a");
        if (link) link.removeAttribute("aria-current");
      });
      defaultCurrentLinks.forEach(function (link) { link.setAttribute("aria-current", "page"); });
      return;
    }

    var selectedId = selected.id;
    var publishStage = selectedId === "stage-youtube" || selectedId === "stage-facebook";
    bookMain.classList.add("is-stage-focused");
    bookMain.classList.toggle("is-publish-focused", publishStage);
    bookMain.querySelectorAll(".rail > li").forEach(function (item) {
      var visible = item === selected || (publishStage && (item.id === "stage-youtube" || item.id === "stage-facebook"));
      item.classList.toggle("is-workspace-hidden", !visible);
      item.classList.toggle("is-workspace-selected", visible);
    });

    var titleByStage = {
      "stage-paint": "Pictures",
      "stage-script": "Script",
      "stage-voices": "Voices",
      "stage-animation": "Animation",
      "stage-render": "Video",
      "stage-build": "Book editions",
      "stage-youtube": "Publish",
      "stage-facebook": "Publish"
    };
    if (workspaceHeading) workspaceHeading.textContent = titleByStage[selectedId] || "Workspace";
    document.querySelectorAll(".stage-nav li").forEach(function (item) {
      var link = item.querySelector("a");
      var active = link && (link.hash === "#" + selectedId || (publishStage && link.hash === "#stage-youtube"));
      item.classList.toggle("is-view", Boolean(active));
      if (link) {
        if (active) link.setAttribute("aria-current", "page");
        else if (link.getAttribute("aria-current") === "page") link.removeAttribute("aria-current");
      }
    });
    window.setTimeout(function () { selected.scrollIntoView({ block: "start" }); }, 0);
  }

  if (bookMain) {
    window.addEventListener("hashchange", focusBookStage);
    focusBookStage();
  }

  function setTabs(buttons, selected, panels, panelPrefix) {
    buttons.forEach(function (button) {
      var active = button === selected;
      button.classList.toggle("active", active);
      button.setAttribute("aria-selected", active ? "true" : "false");
    });
    panels.forEach(function (panel) {
      panel.hidden = panel.id !== panelPrefix + selected.dataset.bottomTab;
    });
  }

  var bottomTabs = Array.prototype.slice.call(document.querySelectorAll("[data-bottom-tab]"));
  var bottomPanels = Array.prototype.slice.call(document.querySelectorAll(".bottom-panel"));
  bottomTabs.forEach(function (button) {
    button.addEventListener("click", function () {
      setTabs(bottomTabs, button, bottomPanels, "activity-");
    });
  });

  function togglePanel(name) {
    app.classList.toggle("is-" + name + "-collapsed");
  }
  document.querySelectorAll("[data-collapse]").forEach(function (button) {
    button.addEventListener("click", function () { togglePanel(button.dataset.collapse); });
  });
  document.querySelectorAll("[data-toggle-panel]").forEach(function (button) {
    button.addEventListener("click", function () { togglePanel(button.dataset.togglePanel); });
  });

  document.querySelectorAll("[data-resize]").forEach(function (handle) {
    var axis = handle.dataset.resize === "bottom" ? "y" : "x";
    var initialPoint = 0;
    var initialSize = 0;
    var variable = handle.dataset.resize === "right"
      ? "--workspace-right-width"
      : "--workspace-bottom-height";
    handle.addEventListener("pointerdown", function (event) {
      initialPoint = axis === "x" ? event.clientX : event.clientY;
      initialSize = parseInt(getComputedStyle(app).getPropertyValue(variable), 10);
      handle.classList.add("dragging");
      handle.setPointerCapture(event.pointerId);
    });
    handle.addEventListener("pointermove", function (event) {
      if (!handle.hasPointerCapture(event.pointerId)) return;
      var point = axis === "x" ? event.clientX : event.clientY;
      var delta = point - initialPoint;
      if (handle.dataset.resize === "right") delta = -delta;
      if (handle.dataset.resize === "bottom") delta = initialPoint - point;
      var min = axis === "y" ? 110 : 210;
      var max = axis === "y" ? 360 : 380;
      var size = Math.min(max, Math.max(min, initialSize + delta));
      app.style.setProperty(variable, size + "px");
    });
    function finish() { handle.classList.remove("dragging"); }
    handle.addEventListener("pointerup", finish);
    handle.addEventListener("pointercancel", finish);
    handle.addEventListener("keydown", function (event) {
      if (!["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(event.key)) return;
      event.preventDefault();
      var delta = event.key === "ArrowLeft" || event.key === "ArrowUp" ? -12 : 12;
      if (handle.dataset.resize === "right") delta = -delta;
      if (handle.dataset.resize === "bottom") delta = -delta;
      var current = parseInt(getComputedStyle(app).getPropertyValue(variable), 10);
      var min = axis === "y" ? 110 : 210;
      var max = axis === "y" ? 360 : 380;
      app.style.setProperty(variable, Math.min(max, Math.max(min, current + delta)) + "px");
    });
  });
})();
