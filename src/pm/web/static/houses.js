/* House toggle: seven houses, a ground rocker where the house has both grounds. Tokens only.
   The first house listed is the default. The choice is stored in localStorage and restored on load. */
(function () {
  var HOUSES = [
    ["console", "Console", ["dark", "light"]],
    ["cartotheca", "Cartotheca", ["light", "dark"]],
    ["apothecary", "Apothecary", ["light"]],
    ["scriptorium", "Scriptorium", ["light", "dark"]],
    ["regatta", "Regatta", ["light"]],
    ["belvedere", "Belvedere", ["light"]],
    ["fitzgerald", "Fitzgerald", ["dark", "light"]]
  ];
  var root = document.documentElement;
  function grounds(h) { for (var i = 0; i < HOUSES.length; i++) if (HOUSES[i][0] === h) return HOUSES[i][2]; return ["light"]; }
  function get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
  function set(k, v) { try { localStorage.setItem(k, v); } catch (e) {} }
  function apply(house, ground) {
    var g = grounds(house);
    if (g.indexOf(ground) < 0) ground = g[0];
    root.setAttribute("data-house", house);
    root.setAttribute("data-ground", ground);
    set("pm.house", house); set("pm.ground", ground);
    document.querySelectorAll(".houses button").forEach(function (b) {
      b.setAttribute("aria-selected", b.dataset.house === house ? "true" : "false");
    });
    var rk = document.querySelector(".rocker");
    if (rk) {
      rk.hidden = g.length < 2;
      rk.querySelectorAll("button").forEach(function (b) { b.setAttribute("aria-pressed", b.dataset.ground === ground ? "true" : "false"); });
    }
  }
  var house = get("pm.house") || "console";
  if (!HOUSES.some(function (h) { return h[0] === house; })) house = "console";
  var ground = get("pm.ground") || grounds(house)[0];
  apply(house, ground);
  document.addEventListener("DOMContentLoaded", function () {
    var strip = document.querySelector(".houses");
    if (strip) strip.addEventListener("click", function (e) {
      var b = e.target.closest("button[data-house]");
      if (b) apply(b.dataset.house, root.getAttribute("data-ground"));
    });
    var rk = document.querySelector(".rocker");
    if (rk) rk.addEventListener("click", function (e) {
      var b = e.target.closest("button[data-ground]");
      if (b) apply(root.getAttribute("data-house"), b.dataset.ground);
    });
    apply(root.getAttribute("data-house"), root.getAttribute("data-ground"));
  });
})();
