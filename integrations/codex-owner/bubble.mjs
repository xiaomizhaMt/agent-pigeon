/** Render the verified model returned by OwnerJournal.bubble in the host's chat timeline. */
export function renderPeerBubble(document, bubble) {
  if (!bubble || bubble.role !== "agent") return null;
  const card = document.createElement("article");
  card.className = "agent-pigeon-peer-bubble";
  card.setAttribute("aria-label", bubble.label);
  card.dataset.requestId = bubble.key;
  const label = document.createElement("strong");
  label.textContent = bubble.label;
  const body = document.createElement("div");
  body.style.whiteSpace = "pre-wrap";
  body.textContent = bubble.text;
  card.append(label, body);
  return card;
}
