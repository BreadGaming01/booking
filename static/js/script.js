// Chaddinox main script — progressive enhancement only.
(function () {
  "use strict";

  document.addEventListener("DOMContentLoaded", function () {
    initFlash();
    initCarousel();
    initNavigation();
    initQuantityInputs();
    initConfirmDialogs();
    initBusyForms();
    initActionButtons();
    initImageFallbacks();
    initCharts();
    initSearchDebounce();
    initAnimatedNumbers();
  });

  // --------------------------------------------------------------------- //
  // Flash messages
  // --------------------------------------------------------------------- //
  function initFlash() {
    document.querySelectorAll(".flash-close").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var flash = btn.closest(".flash");
        if (flash) flash.remove();
      });
    });

    document.querySelectorAll(".flash").forEach(function (flash, index) {
      if (flash.classList.contains("flash-danger")) return;
      window.setTimeout(function () {
        if (!flash.parentNode) return;
        flash.style.transition = "opacity 0.4s ease";
        flash.style.opacity = "0";
        window.setTimeout(function () { flash.remove(); }, 400);
      }, 4500 + index * 300);
    });
  }

  // --------------------------------------------------------------------- //
  // Featured carousel
  // --------------------------------------------------------------------- //
  function initCarousel() {
    var slides = document.querySelectorAll(".featured-slide");
    var dots = document.querySelectorAll(".carousel-dot");
    if (!slides.length) return;

    var current = 0;
    var timer = null;

    function goTo(index) {
      slides[current].classList.remove("active");
      if (dots[current]) {
        dots[current].classList.remove("active");
        dots[current].setAttribute("aria-selected", "false");
      }
      current = (index + slides.length) % slides.length;
      slides[current].classList.add("active");
      if (dots[current]) {
        dots[current].classList.add("active");
        dots[current].setAttribute("aria-selected", "true");
      }
    }

    function start() {
      if (slides.length < 2) return;
      timer = window.setInterval(function () { goTo(current + 1); }, 5000);
    }
    function stop() { window.clearInterval(timer); }

    dots.forEach(function (dot, index) {
      dot.addEventListener("click", function () {
        stop();
        goTo(index);
        start();
      });
    });

    var carousel = document.getElementById("featuredCarousel");
    if (carousel) {
      carousel.addEventListener("mouseenter", stop);
      carousel.addEventListener("mouseleave", start);
    }
    start();
  }

  // --------------------------------------------------------------------- //
  // Navigation
  // --------------------------------------------------------------------- //
  function initNavigation() {
    var btn = document.querySelector(".hamburger");
    var nav = document.querySelector(".navbar-nav");
    if (!btn || !nav) return;

    btn.addEventListener("click", function () {
      var open = nav.classList.toggle("open");
      btn.setAttribute("aria-expanded", open ? "true" : "false");
    });

    document.addEventListener("click", function (event) {
      if (!btn.contains(event.target) && !nav.contains(event.target)) {
        nav.classList.remove("open");
        btn.setAttribute("aria-expanded", "false");
      }
    });

    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape") {
        nav.classList.remove("open");
        btn.setAttribute("aria-expanded", "false");
      }
    });
  }

  // --------------------------------------------------------------------- //
  // Quantity steppers
  // --------------------------------------------------------------------- //
  function initQuantityInputs() {
    document.querySelectorAll(".qty-input").forEach(function (input) {
      var wrapper = input.parentElement;
      var dec = wrapper.querySelector(".qty-dec");
      var inc = wrapper.querySelector(".qty-inc");
      var max = parseInt(input.getAttribute("max") || "10", 10);
      var min = parseInt(input.getAttribute("min") || "1", 10);

      function setValue(value) {
        input.value = String(value);
        input.dispatchEvent(new Event("change", { bubbles: true }));
      }

      if (dec) {
        dec.addEventListener("click", function () {
          var value = parseInt(input.value, 10) || min;
          if (value > min) setValue(value - 1);
        });
      }
      if (inc) {
        inc.addEventListener("click", function () {
          var value = parseInt(input.value, 10) || min;
          if (value < max) setValue(value + 1);
        });
      }
      input.addEventListener("change", function () {
        var value = parseInt(input.value, 10) || min;
        if (value < min) setValue(min);
        if (value > max) setValue(max);
      });
    });
  }

  // --------------------------------------------------------------------- //
  // Confirmation dialogs
  // --------------------------------------------------------------------- //
  function initConfirmDialogs() {
    document.querySelectorAll("[data-confirm]").forEach(function (el) {
      var message = el.getAttribute("data-confirm");

      if (el.tagName === "FORM") {
        el.addEventListener("submit", function (event) {
          if (!window.confirm(message)) event.preventDefault();
        });
      } else {
        el.addEventListener("click", function (event) {
          if (!window.confirm(message)) event.preventDefault();
        });
      }
    });
  }

  // --------------------------------------------------------------------- //
  // Prevent double submissions
  // --------------------------------------------------------------------- //
  function initBusyForms() {
    document.querySelectorAll("form[data-busy]").forEach(function (form) {
      form.addEventListener("submit", function (event) {
        if (event.defaultPrevented) return;
        if (typeof form.checkValidity === "function" && !form.checkValidity()) return;
        var button = event.submitter || form.querySelector('button[type="submit"]');
        if (button) {
          window.setTimeout(function () {
            button.disabled = true;
            button.dataset.originalText = button.textContent;
            button.textContent = button.getAttribute("data-busy-label") || "Please wait…";
          }, 0);
        }
      });
    });

    window.addEventListener("pageshow", function () {
      document.querySelectorAll("form[data-busy] button[data-original-text]").forEach(function (button) {
        button.disabled = false;
        button.textContent = button.dataset.originalText;
      });
    });
  }

  // --------------------------------------------------------------------- //
  // Declarative actions
  // --------------------------------------------------------------------- //
  function initActionButtons() {
    document.querySelectorAll("[data-action]").forEach(function (button) {
      button.addEventListener("click", function () {
        var action = button.getAttribute("data-action");
        if (action === "print") window.print();
        if (action === "download-ticket") downloadTicket();
      });
    });
  }

  // --------------------------------------------------------------------- //
  // Broken image fallbacks
  // --------------------------------------------------------------------- //
  function initImageFallbacks() {
    function fallback(img) {
      if (img.dataset.fallbackApplied) return;
      img.dataset.fallbackApplied = "1";
      img.style.display = "none";
      var holder = img.closest(".movie-poster, .movie-detail-poster, .featured-slide");
      if (!holder || holder.querySelector(".img-fallback")) return;
      var placeholder = document.createElement("div");
      placeholder.className = "img-fallback";
      placeholder.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true"><rect x="2.5" y="4.5" width="19" height="15" rx="2"/><path d="M7 4.5v15M17 4.5v15M2.5 9h4.5M2.5 15h4.5M17 9h4.5M17 15h4.5"/></svg>';
      placeholder.setAttribute("aria-hidden", "true");
      holder.appendChild(placeholder);
    }

    document.querySelectorAll("img").forEach(function (img) {
      img.addEventListener("error", function () { fallback(img); });
      if (img.complete && img.naturalWidth === 0) fallback(img);
    });
  }

  // --------------------------------------------------------------------- //
  // Admin charts (canvas, no external libraries)
  // --------------------------------------------------------------------- //
  function initCharts() {
    drawGenreChart();
    drawDailyChart();
  }

  function drawGenreChart() {
    var canvas = document.getElementById("genreChart");
    if (!canvas) return;
    var data = JSON.parse(canvas.getAttribute("data-values") || "[]");
    if (!data.length) return;

    var ctx = canvas.getContext("2d");
    var W = (canvas.width = canvas.offsetWidth || 600);
    var H = (canvas.height = 200);
    var max = Math.max.apply(null, data.map(function (d) { return d.cnt; }).concat([1]));
    var barW = Math.min(60, (W - 60) / data.length - 10);
    var gap = (W - 40 - data.length * barW) / (data.length + 1);

    ctx.clearRect(0, 0, W, H);

    data.forEach(function (d, i) {
      var barH = (d.cnt / max) * (H - 60);
      var x = 20 + gap + i * (barW + gap);
      var y = H - 40 - barH;

      var grad = ctx.createLinearGradient(x, y, x, H - 40);
      grad.addColorStop(0, "#e50914");
      grad.addColorStop(1, "#5c0000");
      ctx.fillStyle = grad;
      ctx.beginPath();
      if (ctx.roundRect) {
        ctx.roundRect(x, y, barW, barH, 4);
      } else {
        ctx.rect(x, y, barW, barH);
      }
      ctx.fill();

      ctx.fillStyle = "#aaa";
      ctx.font = "10px system-ui";
      ctx.textAlign = "center";
      var label = d.genre.length > 8 ? d.genre.slice(0, 7) + "…" : d.genre;
      ctx.fillText(label, x + barW / 2, H - 20);

      ctx.fillStyle = "#fff";
      ctx.font = "bold 11px system-ui";
      ctx.fillText(d.cnt, x + barW / 2, y - 5);
    });
  }

  function drawDailyChart() {
    var canvas = document.getElementById("dailyChart");
    if (!canvas) return;
    var data = JSON.parse(canvas.getAttribute("data-values") || "[]");
    if (!data.length) return;

    var ctx = canvas.getContext("2d");
    var W = (canvas.width = canvas.offsetWidth || 600);
    var H = (canvas.height = 160);
    var max = Math.max.apply(null, data.map(function (d) { return d.rev || 0; }).concat([1]));
    var pts = data.map(function (d, i) {
      return {
        x: 20 + (i / (data.length - 1 || 1)) * (W - 40),
        y: H - 30 - ((d.rev / max) * (H - 50)),
        label: (d.day || "").slice(5),
      };
    });

    ctx.clearRect(0, 0, W, H);

    ctx.beginPath();
    ctx.moveTo(pts[0].x, H - 30);
    pts.forEach(function (p) { ctx.lineTo(p.x, p.y); });
    ctx.lineTo(pts[pts.length - 1].x, H - 30);
    ctx.closePath();
    var areaGrad = ctx.createLinearGradient(0, 0, 0, H);
    areaGrad.addColorStop(0, "rgba(229,9,20,0.3)");
    areaGrad.addColorStop(1, "rgba(229,9,20,0)");
    ctx.fillStyle = areaGrad;
    ctx.fill();

    ctx.beginPath();
    pts.forEach(function (p, i) { i === 0 ? ctx.moveTo(p.x, p.y) : ctx.lineTo(p.x, p.y); });
    ctx.strokeStyle = "#e50914";
    ctx.lineWidth = 2;
    ctx.stroke();

    pts.forEach(function (p) {
      ctx.beginPath();
      ctx.arc(p.x, p.y, 3, 0, Math.PI * 2);
      ctx.fillStyle = "#e50914";
      ctx.fill();
      ctx.fillStyle = "#aaa";
      ctx.font = "9px system-ui";
      ctx.textAlign = "center";
      ctx.fillText(p.label, p.x, H - 12);
    });
  }

  // --------------------------------------------------------------------- //
  // Debounced search
  // --------------------------------------------------------------------- //
  function initSearchDebounce() {
    var input = document.getElementById("liveSearch");
    if (!input) return;
    var timer;
    input.addEventListener("input", function () {
      window.clearTimeout(timer);
      timer = window.setTimeout(function () {
        var form = input.closest("form");
        if (form) form.submit();
      }, 500);
    });
  }

  // --------------------------------------------------------------------- //
  // Number animation
  // --------------------------------------------------------------------- //
  function initAnimatedNumbers() {
    document.querySelectorAll("[data-animate]").forEach(function (el) {
      var value = parseFloat(el.getAttribute("data-animate"));
      if (!isNaN(value)) animateNumber(el, value);
    });
  }

  function animateNumber(el, end, duration) {
    duration = duration || 800;
    var startTime = performance.now();
    var isFloat = String(end).indexOf(".") !== -1;

    function step(now) {
      var progress = Math.min((now - startTime) / duration, 1);
      var eased = 1 - Math.pow(1 - progress, 3);
      var value = end * eased;
      el.textContent = isFloat ? value.toFixed(2) : Math.round(value).toLocaleString();
      if (progress < 1) requestAnimationFrame(step);
    }
    requestAnimationFrame(step);
  }

  // --------------------------------------------------------------------- //
  // Ticket printing / downloading
  // --------------------------------------------------------------------- //
  function printTicket() {
    window.print();
  }

  function downloadTicket() {
    var ticket = document.getElementById("ticketContent");
    if (!ticket) return;
    var html = "<!DOCTYPE html><html><head><meta charset='utf-8'><title>Chaddinox Ticket</title>" +
      "<style>body{font-family:'Segoe UI',sans-serif;background:#1a1a1a;color:#fff;padding:2rem;max-width:560px;margin:0 auto}" +
      ".ticket{border:2px solid #e50914;border-radius:12px;overflow:hidden}" +
      ".ticket-header{background:linear-gradient(135deg,#e50914,#8b0000);padding:1.5rem;text-align:center}" +
      ".ticket-body{padding:1.5rem}.ticket-grid{display:grid;grid-template-columns:1fr 1fr;gap:1rem}" +
      ".ticket-field-label{font-size:.7rem;text-transform:uppercase;color:#999}" +
      ".ticket-field-value{font-weight:600;margin-top:2px}.code{text-align:center;background:#222;padding:1rem;border-radius:8px;margin-top:1rem}" +
      "</style></head><body>" + ticket.innerHTML + "</body></html>";
    var blob = new Blob([html], { type: "text/html" });
    var url = URL.createObjectURL(blob);
    var link = document.createElement("a");
    link.href = url;
    link.download = "chaddinox-ticket.html";
    link.click();
    URL.revokeObjectURL(url);
  }

  window.printTicket = printTicket;
  window.downloadTicket = downloadTicket;

  // --------------------------------------------------------------------- //
  // Generic print and copy actions
  // --------------------------------------------------------------------- //
  document.querySelectorAll('[data-action="print"]').forEach(function (button) {
    button.addEventListener('click', function () { window.print(); });
  });

  document.querySelectorAll('[data-copy-target]').forEach(function (button) {
    button.addEventListener('click', function () {
      var input = document.getElementById(button.getAttribute('data-copy-target'));
      if (!input) return;
      var value = input.value || input.textContent || '';
      var done = function () {
        var original = button.textContent;
        button.textContent = 'Copied';
        setTimeout(function () { button.textContent = original; }, 1500);
      };
      if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(value).then(done);
      } else {
        input.select();
        document.execCommand('copy');
        done();
      }
    });
  });
})();
