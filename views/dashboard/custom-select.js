/**
 * 自绘下拉菜单组件：保留原生 <select> 作为可访问数据源与状态源，
 * 渲染与面板输入框一致的 8px 圆角触发器和浮层菜单。
 */

const instances = new Set();

function closeAll(except = null) {
  for (const instance of instances) {
    if (instance !== except) instance.close();
  }
}

document.addEventListener("click", (event) => {
  for (const instance of instances) {
    if (!instance.root.contains(event.target)) {
      instance.close();
    }
  }
});

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") closeAll();
});

export class CustomSelect {
  constructor(selectEl, { alignRight = false, placeholder = "请选择" } = {}) {
    this.select = selectEl;
    this.placeholder = placeholder;
    this.openState = false;
    this.focusedIndex = -1;

    this.select.classList.add("sr-only-select");
    this.select.tabIndex = -1;

    this.root = document.createElement("div");
    this.root.className = "custom-select";

    this.trigger = document.createElement("button");
    this.trigger.type = "button";
    this.trigger.className = "custom-select-trigger";
    this.trigger.setAttribute("aria-haspopup", "listbox");
    this.trigger.setAttribute("aria-expanded", "false");
    if (selectEl.getAttribute("aria-label")) {
      this.trigger.setAttribute("aria-label", selectEl.getAttribute("aria-label"));
    }

    this.labelEl = document.createElement("span");
    this.labelEl.className = "custom-select-label";

    this.caretEl = document.createElement("span");
    this.caretEl.className = "custom-select-caret";
    this.caretEl.setAttribute("aria-hidden", "true");
    this.caretEl.innerHTML =
      '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>';

    this.trigger.append(this.labelEl, this.caretEl);

    this.menu = document.createElement("div");
    this.menu.className = `custom-select-menu hidden${alignRight ? " align-right" : ""}`;
    this.menu.setAttribute("role", "listbox");

    this.select.parentNode.insertBefore(this.root, this.select);
    this.root.append(this.select, this.trigger, this.menu);

    this.trigger.addEventListener("click", (event) => {
      event.stopPropagation();
      if (this.select.disabled) return;
      this.toggle();
    });

    this.trigger.addEventListener("keydown", (event) => this._onKeydown(event));
    this.select.addEventListener("change", () => this.sync());

    instances.add(this);
    this.sync();
  }

  _options() {
    return [...this.select.options];
  }

  sync() {
    const options = this._options();
    const selected = options.find((opt) => opt.value === this.select.value) || options[0];
    this.labelEl.textContent = selected ? selected.textContent : this.placeholder;
    this.trigger.disabled = Boolean(this.select.disabled) || options.length === 0;
    this.root.classList.toggle("disabled", this.trigger.disabled);

    this.menu.replaceChildren();
    if (!options.length) {
      const empty = document.createElement("div");
      empty.className = "custom-select-empty";
      empty.textContent = "暂无可选项";
      this.menu.append(empty);
      return;
    }

    options.forEach((opt, index) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `custom-select-option${opt.value === this.select.value ? " selected" : ""}`;
      btn.setAttribute("role", "option");
      btn.setAttribute("aria-selected", String(opt.value === this.select.value));
      btn.disabled = Boolean(opt.disabled);

      const text = document.createElement("span");
      text.textContent = opt.textContent;
      btn.append(text);

      if (opt.value === this.select.value) {
        const check = document.createElement("span");
        check.setAttribute("aria-hidden", "true");
        check.textContent = "✓";
        btn.append(check);
      }

      btn.addEventListener("click", (event) => {
        event.stopPropagation();
        if (opt.disabled) return;
        const changed = this.select.value !== opt.value;
        this.select.value = opt.value;
        this.close();
        this.sync();
        if (changed) {
          this.select.dispatchEvent(new Event("change", { bubbles: true }));
          this.select.dispatchEvent(new Event("input", { bubbles: true }));
        }
        this.trigger.focus();
      });

      btn.addEventListener("mouseenter", () => {
        this.focusedIndex = index;
        this._highlightFocused();
      });

      this.menu.append(btn);
    });
  }

  _highlightFocused() {
    const items = [...this.menu.querySelectorAll(".custom-select-option")];
    items.forEach((el, i) => el.classList.toggle("focused", i === this.focusedIndex));
  }

  _onKeydown(event) {
    const options = this._options();
    if (!options.length) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (!this.openState) {
        this.open();
        return;
      }
      const delta = event.key === "ArrowDown" ? 1 : -1;
      this.focusedIndex = (this.focusedIndex + delta + options.length) % options.length;
      this._highlightFocused();
    } else if (event.key === "Enter" || event.key === " ") {
      if (this.openState && this.focusedIndex >= 0) {
        event.preventDefault();
        const items = this.menu.querySelectorAll(".custom-select-option");
        items[this.focusedIndex]?.click();
      } else if (event.key === " ") {
        event.preventDefault();
        this.open();
      }
    }
  }

  open() {
    if (this.select.disabled) return;
    closeAll(this);
    this.sync();
    this.openState = true;
    this.root.classList.add("open");
    this.menu.classList.remove("hidden");
    this.trigger.setAttribute("aria-expanded", "true");
    const options = this._options();
    this.focusedIndex = Math.max(0, options.findIndex((o) => o.value === this.select.value));
    this._highlightFocused();
  }

  close() {
    if (!this.openState) return;
    this.openState = false;
    this.root.classList.remove("open");
    this.menu.classList.add("hidden");
    this.trigger.setAttribute("aria-expanded", "false");
  }

  toggle() {
    if (this.openState) this.close();
    else this.open();
  }

  destroy() {
    instances.delete(this);
  }
}
