import { isEn, t } from "./i18n.js";
import type { HardwareSpecRef } from "./types.js";

const HARDWARE_CATALOG_EN: Record<
  string,
  Pick<HardwareSpecRef, "vram" | "ram_standard" | "note">
> = {
  CPU: {
    vram: "No GPU",
    ram_standard: "~12.7 GB",
    note: "Lightweight scripts, data cleaning & debugging",
  },
  T4: {
    vram: "15 GB",
    ram_standard: "~12.7 GB",
    note: "Entry GPU · inference & small/medium models",
  },
  L4: {
    vram: "22.5 GB",
    ram_standard: "~53 GB",
    note: "Value GPU · fixed High-RAM tier",
  },
  G4: {
    vram: "96 GB (RTX PRO 6000)",
    ram_standard: "Fixed High-RAM",
    note: "Workstation-class GPU · single fixed tier",
  },
  A100: {
    vram: "40 / 80 GB",
    ram_standard: "~83.5 GB",
    note: "Flagship training GPU · LLM fine-tuning",
  },
  H100: {
    vram: "80 GB",
    ram_standard: "~167 GB",
    note: "Large-scale training & inference · fixed High-RAM",
  },
  V5E1: {
    vram: "16 GB HBM",
    ram_standard: "~47 GB",
    note: "TPU v5e-1 · JAX / PyTorch XLA",
  },
  V6E1: {
    vram: "32 GB HBM",
    ram_standard: "~170 GB",
    note: "TPU v6e-1 · high-bandwidth matrix acceleration",
  },
};

export const FALLBACK_CATALOG: Record<string, HardwareSpecRef> = {
  CPU: {
    vram: "No GPU",
    ram_standard: "~12.7 GB",
    ram_high_mem: "~51 GB",
    supports_high_mem: true,
    note: "Lightweight scripts, data cleaning & debugging",
  },
  T4: {
    vram: "15 GB",
    ram_standard: "~12.7 GB",
    ram_high_mem: "~51 GB",
    supports_high_mem: true,
    note: "Entry GPU · inference & small/medium models",
  },
  L4: {
    vram: "22.5 GB",
    ram_standard: "~53 GB",
    ram_high_mem: null,
    supports_high_mem: false,
    note: "Value GPU · fixed High-RAM tier",
  },
  G4: {
    vram: "96 GB (RTX PRO 6000)",
    ram_standard: "Fixed High-RAM",
    ram_high_mem: null,
    supports_high_mem: false,
    note: "Workstation-class GPU · single fixed tier",
  },
  A100: {
    vram: "40 / 80 GB",
    ram_standard: "~83.5 GB",
    ram_high_mem: "~167 GB",
    supports_high_mem: true,
    note: "Flagship training GPU · LLM fine-tuning",
  },
  H100: {
    vram: "80 GB",
    ram_standard: "~167 GB",
    ram_high_mem: null,
    supports_high_mem: false,
    note: "Large-scale training & inference · fixed High-RAM",
  },
  V5E1: {
    vram: "16 GB HBM",
    ram_standard: "~47 GB",
    ram_high_mem: null,
    supports_high_mem: false,
    note: "TPU v5e-1 · JAX / PyTorch XLA",
  },
  V6E1: {
    vram: "32 GB HBM",
    ram_standard: "~170 GB",
    ram_high_mem: null,
    supports_high_mem: false,
    note: "TPU v6e-1 · high-bandwidth matrix acceleration",
  },
};

export function localizeHardwareSpec(hw: string, raw: HardwareSpecRef): HardwareSpecRef {
  const key = (hw || "CPU").toUpperCase();
  if (isEn()) {
    const en = HARDWARE_CATALOG_EN[key];
    if (en) {
      return {
        ...raw,
        vram: en.vram,
        ram_standard: en.ram_standard,
        note: en.note,
      };
    }
    return {
      ...raw,
      vram: raw.vram === "无 GPU" ? "No GPU" : raw.vram,
      ram_standard: raw.ram_standard === "固定高内存" ? "Fixed High-RAM" : raw.ram_standard,
      note: raw.note,
    };
  }
  const zhNotes: Record<string, Pick<HardwareSpecRef, "vram" | "ram_standard" | "note">> = {
    CPU: {
      vram: t("无 GPU", "No GPU"),
      ram_standard: "~12.7 GB",
      note: t("轻量脚本、数据清洗与调试", "Lightweight scripts, data cleaning & debugging"),
    },
    T4: {
      vram: "15 GB",
      ram_standard: "~12.7 GB",
      note: t("入门 GPU · 推理与中小模型", "Entry GPU · inference & small/medium models"),
    },
    L4: {
      vram: "22.5 GB",
      ram_standard: "~53 GB",
      note: t("高性价比 GPU · 固定高内存规格", "Value GPU · fixed High-RAM tier"),
    },
    G4: {
      vram: "96 GB (RTX PRO 6000)",
      ram_standard: t("固定高内存", "Fixed High-RAM"),
      note: t("新一代工作站级 GPU · 固定单一规格", "Workstation-class GPU · single fixed tier"),
    },
    A100: {
      vram: "40 / 80 GB",
      ram_standard: "~83.5 GB",
      note: t("旗舰训练 GPU · 大模型微调", "Flagship training GPU · LLM fine-tuning"),
    },
    H100: {
      vram: "80 GB",
      ram_standard: "~167 GB",
      note: t("超大规模训练与推理 · 固定高内存规格", "Large-scale training & inference · fixed High-RAM"),
    },
    V5E1: {
      vram: "16 GB HBM",
      ram_standard: "~47 GB",
      note: "TPU v5e-1 · JAX / PyTorch XLA",
    },
    V6E1: {
      vram: "32 GB HBM",
      ram_standard: "~170 GB",
      note: t("TPU v6e-1 · 高带宽矩阵加速", "TPU v6e-1 · high-bandwidth matrix acceleration"),
    },
  };
  const zh = zhNotes[key];
  if (zh) {
    return {
      ...raw,
      vram: zh.vram,
      ram_standard: zh.ram_standard,
      note: zh.note,
    };
  }
  return raw;
}

export const ICONS = {
  logo: `<svg class="brand-logo" viewBox="-10 -10 148 148" fill="none" aria-hidden="true">
    <path fill="#F9AB00" d="M90.437 26.434c-20.748 0-37.567 16.82-37.567 37.567c0 20.748 16.82 37.563 37.567 37.563C111.181 101.564 128 84.749 128 64s-16.82-37.567-37.563-37.567zm0 55.651c-9.992 0-18.088-8.096-18.088-18.084c0-9.992 8.096-18.088 18.088-18.088c9.988 0 18.084 8.096 18.084 18.088c0 9.988-8.096 18.084-18.084 18.084z"/>
    <path fill="#F9AB00" d="M50.477 76.664v-.008a18.02 18.02 0 0 1-12.91 5.43c-9.992 0-18.088-8.097-18.088-18.085c0-9.992 8.096-18.088 18.088-18.088c5.092 0 9.686 2.11 12.973 5.499l10.434-16.764c-6.423-5.127-14.551-8.214-23.407-8.214C16.819 26.434 0 43.254 0 64.001c0 20.748 16.82 37.563 37.567 37.563c8.801 0 16.882-3.051 23.286-8.12z"/>
    <path fill="#E8710A" d="M19.479 64c0-4.974 2.01-9.474 5.256-12.745l-13.51-14.018C4.302 44.048 0 53.519 0 64c0 10.43 4.258 19.866 11.124 26.674L24.853 76.86A18.03 18.03 0 0 1 19.479 64m83.841-12.686a18.03 18.03 0 0 1 5.201 12.687c0 9.988-8.096 18.084-18.084 18.084c-5.084 0-9.667-2.1-12.953-5.476L63.57 90.232c6.823 6.984 16.33 11.332 26.866 11.332C111.181 101.564 128 84.749 128 64c0-10.255-4.117-19.534-10.771-26.31z"/>
  </svg>`,
  refresh: `<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M13.5 8a5.5 5.5 0 1 1-1.4-3.7"/><path d="M13.5 2.5v2.8h-2.8"/></svg>`,
  bolt: `<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M9.2 1.8 3.6 9h4.1l-.9 5.2L12.4 7H8.3l.9-5.2Z"/></svg>`,
  server: `<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="2.5" width="12" height="4.5" rx="1.2"/><rect x="2" y="9" width="12" height="4.5" rx="1.2"/><circle cx="4.5" cy="4.75" r="0.6" fill="currentColor"/><circle cx="4.5" cy="11.25" r="0.6" fill="currentColor"/></svg>`,
  terminal: `<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="1.8" y="2.5" width="12.4" height="11" rx="2"/><path d="m4.8 6 2.2 2-2.2 2"/><path d="M8.5 10h2.7"/></svg>`,
  play: `<svg class="ico" viewBox="0 0 16 16" fill="currentColor"><path d="M4.5 3.3c0-.7.76-1.14 1.37-.78l7.02 4.18c.59.35.59 1.21 0 1.56l-7.02 4.18c-.61.36-1.37-.08-1.37-.78V3.3Z"/></svg>`,
  plus: `<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M8 3.2v9.6M3.2 8h9.6"/></svg>`,
  copy: `<svg class="ico-sm" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="5.5" y="5.5" width="8" height="8" rx="1.5"/><path d="M10.5 5.5V3.7A1.2 1.2 0 0 0 9.3 2.5H3.7A1.2 1.2 0 0 0 2.5 3.7v5.6a1.2 1.2 0 0 0 1.2 1.2h1.8"/></svg>`,
  check: `<svg class="ico-sm" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="m3.5 8.5 3 3 6-6.5"/></svg>`,
  external: `<svg class="ico-sm" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M6.5 3.5H3.8A1.3 1.3 0 0 0 2.5 4.8v7.4a1.3 1.3 0 0 0 1.3 1.3h7.4a1.3 1.3 0 0 0 1.3-1.3V9.5"/><path d="M9.5 2.5h4v4"/><path d="M13.5 2.5 7.5 8.5"/></svg>`,
  calendar: `<svg class="ico-sm" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="2.2" y="3.2" width="11.6" height="10.6" rx="1.8"/><path d="M5.2 1.8v2.6M10.8 1.8v2.6M2.2 6.8h11.6"/></svg>`,
  stop: `<svg class="ico-sm" viewBox="0 0 16 16" fill="currentColor"><rect x="3.5" y="3.5" width="9" height="9" rx="1.8"/></svg>`,
  chip: `<svg class="ico-sm" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="4.2" y="4.2" width="7.6" height="7.6" rx="1.4"/><path d="M6.2 1.8v2.4M9.8 1.8v2.4M6.2 11.8v2.4M9.8 11.8v2.4M1.8 6.2h2.4M1.8 9.8h2.4M11.8 6.2h2.4M11.8 9.8h2.4"/></svg>`,
  sliders: `<svg class="ico-sm" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"><path d="M2.5 4.5h11M2.5 11.5h11"/><circle cx="6" cy="4.5" r="1.5" fill="var(--bg-primary)"/><circle cx="10.5" cy="11.5" r="1.5" fill="var(--bg-primary)"/></svg>`,
  gear: `<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="8" r="2.2"/><path d="M13.2 9.6a1.1 1.1 0 0 0 .22 1.21l.04.04a1.33 1.33 0 1 1-1.88 1.88l-.04-.04a1.1 1.1 0 0 0-1.21-.22 1.1 1.1 0 0 0-.67 1.01v.12a1.33 1.33 0 1 1-2.66 0v-.06a1.1 1.1 0 0 0-.72-1.01 1.1 1.1 0 0 0-1.21.22l-.04.04a1.33 1.33 0 1 1-1.88-1.88l.04-.04a1.1 1.1 0 0 0 .22-1.21 1.1 1.1 0 0 0-1.01-.67h-.12a1.33 1.33 0 1 1 0-2.66h.06a1.1 1.1 0 0 0 1.01-.72 1.1 1.1 0 0 0-.22-1.21l-.04-.04a1.33 1.33 0 1 1 1.88-1.88l.04.04a1.1 1.1 0 0 0 1.21.22h.05a1.1 1.1 0 0 0 .67-1.01v-.12a1.33 1.33 0 1 1 2.66 0v.06a1.1 1.1 0 0 0 .67 1.01 1.1 1.1 0 0 0 1.21-.22l.04-.04a1.33 1.33 0 1 1 1.88 1.88l-.04.04a1.1 1.1 0 0 0-.22 1.21v.05a1.1 1.1 0 0 0 1.01.67h.12a1.33 1.33 0 1 1 0 2.66h-.06a1.1 1.1 0 0 0-1.01.67Z"/></svg>`,
  sparkle: `<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M8 2v2.4M8 11.6V14M2 8h2.4M11.6 8H14M4 4l1.6 1.6M10.4 10.4 12 12M12 4l-1.6 1.6M5.6 10.4 4 12"/></svg>`,
  close: `<svg class="ico-sm" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M4 4l8 8M12 4l-8 8"/></svg>`,
  alert: `<svg class="ico-sm" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M8 2.2 14 13H2L8 2.2Z"/><path d="M8 6.2v3.2"/><circle cx="8" cy="11.4" r="0.6" fill="currentColor"/></svg>`,
  folder: `<svg class="ico-sm" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M2 4.2A1.4 1.4 0 0 1 3.4 2.8h3l1.4 1.6h4.8A1.4 1.4 0 0 1 14 5.8v6a1.4 1.4 0 0 1-1.4 1.4H3.4A1.4 1.4 0 0 1 2 11.8v-7.6Z"/></svg>`,
  file: `<svg class="ico-sm" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M4 2.2h5.2L12.5 5.5v8.3H4V2.2Z"/><path d="M9.2 2.2v3.3h3.3"/></svg>`,
  trash: `<svg class="ico-sm" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M3 4.5h10M6 4.5V3h4v1.5M4.5 4.5l.7 8.5h5.6l.7-8.5"/></svg>`,
  history: `<svg class="ico-sm" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M2.5 8a5.5 5.5 0 1 0 1.4-3.7"/><path d="M2.5 2.5v2.8h2.8"/><path d="M8 5.2V8l2 1.2"/></svg>`,
  upload: `<svg class="ico-sm" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M8 10.8V3.2M5.2 6 8 3.2 10.8 6"/><path d="M2.8 11.2v1.6A1.2 1.2 0 0 0 4 14h8a1.2 1.2 0 0 0 1.2-1.2v-1.6"/></svg>`,
  download: `<svg class="ico-sm" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M8 2.8v7.6M5.2 7.6 8 10.4l2.8-2.8"/><path d="M2.8 11.2v1.6A1.2 1.2 0 0 0 4 14h8a1.2 1.2 0 0 0 1.2-1.2v-1.6"/></svg>`,
  user: `<svg class="ico-sm" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="5.2" r="2.6"/><path d="M3 13.4c.7-2.4 2.6-3.7 5-3.7s4.3 1.3 5 3.7"/></svg>`,
  chevronDown: `<svg class="ico-sm" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="m4.5 6.3 3.5 3.4 3.5-3.4"/></svg>`,
  drive: `<svg class="ico-sm" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round"><path d="M5.6 2.5h4.8l3.6 6.3-2.4 4.2H4.4L2 8.8l3.6-6.3Z"/><path d="M5.6 2.5 9.2 8.8M2 8.8h12"/></svg>`,
};
