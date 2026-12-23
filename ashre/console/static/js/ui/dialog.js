// Native <dialog> helpers: showModal, first focus on the heading, Esc closes, focus returns to the opener.

export function openDialog(dialog, { opener = document.activeElement, onClose = null } = {}) {
  const restore = () => {
    dialog.removeEventListener("close", restore);
    if (onClose) onClose();
    if (opener && typeof opener.focus === "function" && document.contains(opener)) opener.focus();
  };
  dialog.addEventListener("close", restore);
  for (const btn of dialog.querySelectorAll("[data-close]")) btn.onclick = () => dialog.close();
  if (typeof dialog.showModal === "function") dialog.showModal();
  else dialog.setAttribute("open", "");
  const heading = dialog.querySelector("h2");
  if (heading) heading.focus();
  return () => { if (dialog.open) dialog.close(); };
}

export function closeDialog(dialog) {
  if (dialog && dialog.open) dialog.close();
}
