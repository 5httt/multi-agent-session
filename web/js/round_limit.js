export function roundLimitField(id, limit, max, readonly = false, label = '最多轮次') {
  const unlimited = limit == null;
  const finite = Number.isInteger(limit) ? limit : 3;
  return `<div class="field-group">
    <div class="ins-row">
      <label for="${id}" class="card-actor-role">${label}</label>
      <label class="clean-check">
        <input type="checkbox" id="${id}-unlimited" ${unlimited ? 'checked' : ''} ${readonly ? 'disabled' : ''} />
        <span>不限轮次</span>
      </label>
    </div>
    <input id="${id}" class="input mono" type="number" min="1" max="${max}" step="1" required
      value="${finite}" ${unlimited ? 'hidden' : ''} ${unlimited || readonly ? 'disabled' : ''} />
  </div>`;
}

export function bindRoundLimit(root, id, onChange) {
  const number = root.querySelector('#' + id);
  const toggle = root.querySelector('#' + id + '-unlimited');
  const read = () => toggle.checked ? null : Number(number.value);
  let lastFinite = number.value;
  toggle.addEventListener('change', () => {
    number.hidden = number.disabled = toggle.checked;
    if (!toggle.checked && !number.checkValidity()) number.value = lastFinite;
    onChange?.(read());
  });
  number.addEventListener('change', () => {
    if (number.checkValidity()) {
      lastFinite = number.value;
      onChange?.(read());
    } else if (onChange) {
      number.reportValidity();
      number.value = lastFinite;
    }
  });
  return read;
}
