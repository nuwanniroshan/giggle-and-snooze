(function () {
  "use strict";

  var app = document.querySelector(".desktop-app");
  if (!app) return;
  var bookMain = app.querySelector(".book-main");
  var workspaceHeading = app.querySelector(".workspace-head h1");
  var defaultWorkspaceTitle = workspaceHeading ? workspaceHeading.textContent : "";
  var defaultCurrentLinks = Array.prototype.slice.call(
    app.querySelectorAll('.stage-nav a[aria-current="page"]')
  );

  function focusBookStage() {
    if (!bookMain) return;
    var match = window.location.hash.match(/^#(stage-[a-z-]+)$/);
    var selected = match ? bookMain.querySelector("#" + match[1]) : null;
    if (!selected || !selected.closest(".rail")) {
      bookMain.classList.remove("is-stage-focused");
      bookMain.querySelectorAll(".rail > li").forEach(function (item) {
        item.classList.remove("is-workspace-hidden", "is-workspace-selected");
      });
      if (workspaceHeading) workspaceHeading.textContent = defaultWorkspaceTitle;
      app.querySelectorAll(".stage-nav li").forEach(function (item) {
        item.classList.remove("is-view");
        var link = item.querySelector("a");
        if (link) link.removeAttribute("aria-current");
      });
      defaultCurrentLinks.forEach(function (link) { link.setAttribute("aria-current", "page"); });
      return;
    }

    var selectedId = selected.id;
    var publishStage = selectedId === "stage-youtube";
    bookMain.classList.add("is-stage-focused");
    bookMain.querySelectorAll(".rail > li").forEach(function (item) {
      var visible = item === selected || (publishStage && item.id === "stage-facebook");
      item.classList.toggle("is-workspace-hidden", !visible);
      item.classList.toggle("is-workspace-selected", item === selected);
    });

    var titleByStage = {
      "stage-paint": "Pictures",
      "stage-script": "Script",
      "stage-voices": "Voices",
      "stage-animation": "Animation",
      "stage-render": "Video",
      "stage-build": "Editions",
      "stage-youtube": "Publish"
    };
    if (workspaceHeading) workspaceHeading.textContent = titleByStage[selectedId] || "Workspace";
    app.querySelectorAll(".stage-nav li").forEach(function (item) {
      var link = item.querySelector("a");
      var active = link && link.hash === "#" + selectedId;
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

  var panelTabs = Array.prototype.slice.call(document.querySelectorAll("[data-panel-tab]"));
  var leftPanels = Array.prototype.slice.call(document.querySelectorAll(".left-panel"));
  var leftPanelTitle = document.querySelector("[data-panel-title]");
  panelTabs.forEach(function (button) {
    button.addEventListener("click", function () {
      if (leftPanelTitle) {
        leftPanelTitle.textContent = button.dataset.panelTab === "books" ? "Books" : "Pipeline";
      }
      panelTabs.forEach(function (tab) {
        var active = tab === button;
        tab.classList.toggle("active", active);
        tab.setAttribute("aria-selected", active ? "true" : "false");
      });
      leftPanels.forEach(function (panel) {
        panel.hidden = panel.id !== "left-" + button.dataset.panelTab;
      });
    });
  });

  var leftPanelToggle = document.querySelector('[data-toggle-panel="left"]');
  function updateLeftPanelToggle() {
    if (!leftPanelToggle) return;
    var mobile = window.matchMedia("(max-width: 900px)").matches;
    var expanded = mobile
      ? app.classList.contains("is-left-open")
      : !app.classList.contains("is-left-collapsed");
    leftPanelToggle.setAttribute("aria-expanded", expanded ? "true" : "false");
  }
  function togglePanel(name) {
    if (name === "left" && window.matchMedia("(max-width: 900px)").matches) {
      app.classList.toggle("is-left-open");
      updateLeftPanelToggle();
      return;
    }
    app.classList.toggle("is-" + name + "-collapsed");
    if (name === "left") updateLeftPanelToggle();
  }
  updateLeftPanelToggle();
  window.addEventListener("resize", function () {
    if (!window.matchMedia("(max-width: 900px)").matches) app.classList.remove("is-left-open");
    updateLeftPanelToggle();
  });
  app.addEventListener("click", function (event) {
    if (event.target === app && app.classList.contains("is-left-open")) togglePanel("left");
  });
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
    var variable = handle.dataset.resize === "left"
      ? "--workspace-left-width"
      : handle.dataset.resize === "right" ? "--workspace-right-width" : "--workspace-bottom-height";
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
      var min = axis === "y" ? 110 : handle.dataset.resize === "left" ? 180 : 210;
      var max = axis === "y" ? 360 : handle.dataset.resize === "left" ? 340 : 380;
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
      var min = axis === "y" ? 110 : handle.dataset.resize === "left" ? 180 : 210;
      var max = axis === "y" ? 360 : handle.dataset.resize === "left" ? 340 : 380;
      app.style.setProperty(variable, Math.min(max, Math.max(min, current + delta)) + "px");
    });
  });
})();
