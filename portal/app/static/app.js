// Small progressive enhancements: copy buttons, mobile sidebar, confirm prompts.
document.addEventListener("click", async (event) => {
  const copy = event.target.closest("[data-copy]");
  if (copy) {
    const target = document.querySelector(copy.dataset.copy);
    const text = target ? (target.value ?? target.textContent) : copy.dataset.text;
    try {
      await navigator.clipboard.writeText(text.trim());
      const label = copy.textContent;
      copy.textContent = "복사됨";
      setTimeout(() => (copy.textContent = label), 1400);
    } catch (_) {
      window.prompt("복사하세요", text.trim());
    }
    return;
  }
  const toggle = event.target.closest("[data-toggle-sidebar]");
  if (toggle) {
    document.querySelector(".sidebar")?.classList.toggle("open");
  }
});

document.addEventListener("submit", (event) => {
  const message = event.target.dataset.confirm;
  if (message && !window.confirm(message)) event.preventDefault();
});
