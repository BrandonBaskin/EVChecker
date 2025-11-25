import os
import re
import math
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from dataclasses import dataclass
from typing import List, Optional, Dict, Tuple

from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure


# =========================
#   Data structures
# =========================

@dataclass
class HandStats:
    game_no: str
    stake_bb: float               # big blind in chips
    hero_hole_cards: Optional[str]  # e.g. "AcJc"
    vpip: bool
    pfr: bool
    net_profit_chips: float       # hero result in chips
    hero_stack_bb: Optional[float]
    pot_size_bb: Optional[float]  # final pot size (approx) in BB


@dataclass
class AggregateStats:
    total_hands: int
    total_vpip: int
    total_pfr: int
    total_profit_bb: float
    vpip_pct: float
    pfr_pct: float
    bb_per_100: float
    # keyed by canonical combo string like "AJs", "QQ", "KTo"
    by_combo: Dict[str, Dict[str, float]]


RANK_ORDER = "23456789TJQKA"


# =========================
#   Parsing helpers
# =========================

def split_party_hands(text: str) -> List[str]:
    """
    Party/BetMGM Spins format: each hand starts with
    'Game #XXXXXX starts.'
    """
    pattern = re.compile(r'(?=^Game #\d+ starts\.)', re.MULTILINE)
    return [c.strip() for c in pattern.split(text) if c.strip()]


def scan_hand_histories(paths: List[str]) -> List[str]:
    """
    Given a list of file paths, return list of raw hand blocks.
    """
    blocks: List[str] = []
    for file_path in paths:
        if not os.path.isfile(file_path):
            continue
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read()
        blocks.extend(split_party_hands(text))
    return blocks


def extract_blinds(hand_text: str) -> Optional[float]:
    """
    From lines like:
        Blinds(10/20)
    return big blind = 20.0
    """
    m = re.search(r'Blinds\((\d+)/(\d+)\)', hand_text)
    if not m:
        return None
    _, bb = m.groups()
    return float(bb)


def extract_game_no(hand_text: str) -> str:
    m = re.search(r'#Game No : (\d+)', hand_text)
    return m.group(1) if m else "unknown"


def extract_hero_hole_cards(hand_text: str, hero: str) -> Optional[str]:
    """
    Example:
        Dealt to brandonbaskin [  2c 6c ]
    Case-insensitive on hero name.
    """
    hero_clean = hero.strip()
    pattern = re.compile(
        rf'Dealt to {re.escape(hero_clean)} \[\s*([2-9TJQKA][cdhs])\s+([2-9TJQKA][cdhs])\s*\]',
        re.IGNORECASE,
    )
    m = pattern.search(hand_text)
    if not m:
        return None
    return m.group(1) + m.group(2)



def detect_vpip_and_pfr(hand_text: str, hero: str) -> Tuple[bool, bool]:
    """
    VPIP: hero voluntarily puts chips in preflop.
    PFR : hero raises/shoves preflop.
    """
    lines = hand_text.splitlines()
    vpip = False
    pfr = False
    preflop = False

    for raw_line in lines:
        line = raw_line.strip()

        if line.startswith("** Dealing down cards **"):
            preflop = True
            continue
        if line.startswith("** Dealing Flop **"):
            break
        if not preflop:
            continue

        if not line.startswith(hero):
            continue

        # ignore checks/folds
        if "folds" in line or "checks" in line:
            continue

        # ignore forced postings
        if "posts small blind" in line or "posts big blind" in line or "posts ante" in line:
            continue

        if any(w in line for w in ["calls", "bets", "raises", "is all-In"]):
            vpip = True
        if any(w in line for w in ["bets", "raises", "is all-In"]):
            pfr = True

    return vpip, pfr


def extract_hero_investment_and_winnings(hand_text: str, hero: str) -> Tuple[float, float]:
    """
    Approximate:
      Investment = sum of amounts in [N] in hero lines with bets/calls/raises/blinds/etc.
      Winnings   = sum of 'hero wins X chips' lines.
    """
    invested = 0.0
    won = 0.0

    for raw_line in hand_text.splitlines():
        line = raw_line.strip()

        if line.startswith(hero):
            if any(
                kw in line
                for kw in [
                    "posts small blind",
                    "posts big blind",
                    "posts ante",
                    "calls",
                    "bets",
                    "raises",
                    "is all-In",
                ]
            ):
                for amt in re.findall(r'\[(\d+)\]', line):
                    invested += float(amt)

        if line.startswith(hero + " wins"):
            m = re.search(r'wins\s+([\d,]+)\s+chips', line)
            if m:
                won += float(m.group(1).replace(",", ""))

    return invested, won


def extract_hero_stack_bb(hand_text: str, hero: str, bb: float) -> Optional[float]:
    """
    From seat line:
        Seat 2: brandonbaskin ( 500 )
    """
    pattern = re.compile(
        rf'Seat\s+\d+:\s+{re.escape(hero)}\s+\(\s*([\d,]+)\s*\)'
    )
    m = pattern.search(hand_text)
    if not m or bb <= 0:
        return None
    chips = float(m.group(1).replace(",", ""))
    return chips / bb


def extract_pot_size_bb(hand_text: str, bb: float) -> Optional[float]:
    """
    Approximate pot size from the largest 'X wins N chips' line.
    Good enough for pot-size / big-pot trend analysis.
    """
    max_chips = 0.0
    for raw_line in hand_text.splitlines():
        line = raw_line.strip()
        m = re.search(r'wins\s+([\d,]+)\s+chips', line)
        if m:
            chips = float(m.group(1).replace(",", ""))
            if chips > max_chips:
                max_chips = chips
    if max_chips > 0 and bb > 0:
        return max_chips / bb
    return None


# ---------- Hand combo canonicalization ----------

def canonical_combo(hole: str) -> Optional[str]:
    """
    Turn 'AcJc' -> 'AJs', 'Kh2c' -> 'K2o', 'QsQd' -> 'QQ'
    If hole is malformed, return None.
    """
    if not hole or len(hole) != 4:
        return None
    r1, s1 = hole[0], hole[1]
    r2, s2 = hole[2], hole[3]
    if r1 not in RANK_ORDER or r2 not in RANK_ORDER:
        return None

    # Same rank = pair
    if r1 == r2:
        return r1 + r2

    # Order by rank (higher first)
    if RANK_ORDER.index(r1) < RANK_ORDER.index(r2):
        # r2 is higher
        r1, s1, r2, s2 = r2, s2, r1, s1

    suited = (s1 == s2)
    return f"{r1}{r2}{'s' if suited else 'o'}"


# ---------- Per-hand parser ----------

def parse_hand_party(hand_text: str, hero: str) -> Optional[HandStats]:
    bb = extract_blinds(hand_text)
    if bb is None or bb <= 0:
        return None

    game_no = extract_game_no(hand_text)
    hero_cards = extract_hero_hole_cards(hand_text, hero)
    vpip, pfr = detect_vpip_and_pfr(hand_text, hero)
    invested, won = extract_hero_investment_and_winnings(hand_text, hero)
    net_profit = won - invested
    hero_stack_bb = extract_hero_stack_bb(hand_text, hero, bb)
    pot_bb = extract_pot_size_bb(hand_text, bb)

    return HandStats(
        game_no=game_no,
        stake_bb=bb,
        hero_hole_cards=hero_cards,
        vpip=vpip,
        pfr=pfr,
        net_profit_chips=net_profit,
        hero_stack_bb=hero_stack_bb,
        pot_size_bb=pot_bb,
    )


# =========================
#   Aggregation / stats
# =========================

def aggregate_stats(hands: List[HandStats]) -> AggregateStats:
    total_hands = len(hands)
    total_vpip = sum(1 for h in hands if h.vpip)
    total_pfr = sum(1 for h in hands if h.pfr)

    total_profit_bb = 0.0
    for h in hands:
        if h.stake_bb > 0:
            total_profit_bb += h.net_profit_chips / h.stake_bb

    vpip_pct = (100.0 * total_vpip / total_hands) if total_hands else 0.0
    pfr_pct = (100.0 * total_pfr / total_hands) if total_hands else 0.0
    bb_per_100 = (100.0 * total_profit_bb / total_hands) * 100.0 if total_hands else 0.0
    # careful: we usually define bb_per_100 = (profit_bb / hands) * 100
    # here total_profit_bb is already "bb" units; dividing by hands then *100.

    by_combo: Dict[str, Dict[str, float]] = {}
    for h in hands:
        if not h.hero_hole_cards:
            continue
        combo = canonical_combo(h.hero_hole_cards)
        if not combo:
            continue
        if combo not in by_combo:
            by_combo[combo] = {
                "hands": 0,
                "profit_bb": 0.0,
                "vpip_count": 0,
                "pfr_count": 0,
            }
        entry = by_combo[combo]
        entry["hands"] += 1
        if h.stake_bb > 0:
            entry["profit_bb"] += h.net_profit_chips / h.stake_bb
        if h.vpip:
            entry["vpip_count"] += 1
        if h.pfr:
            entry["pfr_count"] += 1

    return AggregateStats(
        total_hands=total_hands,
        total_vpip=total_vpip,
        total_pfr=total_pfr,
        total_profit_bb=total_profit_bb,
        vpip_pct=vpip_pct,
        pfr_pct=pfr_pct,
        bb_per_100=bb_per_100,
        by_combo=by_combo,
    )


def get_combo_stats(stats: AggregateStats, combo: str) -> Optional[Dict[str, float]]:
    return stats.by_combo.get(combo)


# ---------- Simple rig-check helper ----------

def z_test_vs_baseline(hands: List[HandStats], combo: str, baseline_bb_per_100: float) -> Optional[Dict[str, float]]:
    """
    Very rough: treat per-hand result (in bb) as i.i.d., compute:
      mean_bb_per_hand for combo vs baseline_bb_per_hand.
    Use sample variance for combo and a simple z-score:
        z = (mean_combo - baseline_per_hand) / (std_combo / sqrt(n))
    Return z, p ~ two-sided, and means.

    This is *not* perfect poker math, just a statistical sanity check.
    """
    per_hand_bb = []
    for h in hands:
        if not h.hero_hole_cards:
            continue
        if canonical_combo(h.hero_hole_cards) != combo:
            continue
        if h.stake_bb <= 0:
            continue
        per_hand_bb.append(h.net_profit_chips / h.stake_bb)

    n = len(per_hand_bb)
    if n < 5:
        return None  # not enough data

    mean_combo = sum(per_hand_bb) / n
    # baseline per hand (from bb/100)
    baseline_per_hand = baseline_bb_per_100 / 100.0

    # sample variance
    var = sum((x - mean_combo) ** 2 for x in per_hand_bb) / (n - 1)
    std = math.sqrt(var) if var > 0 else 0.0
    if std == 0:
        return None

    z = (mean_combo - baseline_per_hand) / (std / math.sqrt(n))

    # two-sided p-value using normal approximation
    # p ≈ 2 * (1 - Phi(|z|)), with Phi via erf
    p = 1.0 - 0.5 * (1.0 + math.erf(abs(z) / math.sqrt(2)))
    p *= 2.0

    return {
        "n": n,
        "mean_combo_bb_per_100": mean_combo * 100.0,
        "baseline_bb_per_100": baseline_bb_per_100,
        "z": z,
        "p_two_sided": p,
    }


# =========================
#   Tkinter GUI
# =========================

class HandHistoryAnalyzerApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Party/BetMGM Poker Hand History Analyzer (v0.1)")
        self.geometry("1100x700")

        self.hero_name_var = tk.StringVar(value="brandonbaskin")
        self.loaded_files: List[str] = []
        self.hands: List[HandStats] = []
        self.agg_stats: Optional[AggregateStats] = None

        self._build_ui()

    # ---------- UI Layout ----------

    def _build_ui(self):
        # Top controls: hero name, add files, parse
        top_frame = ttk.Frame(self)
        top_frame.pack(side=tk.TOP, fill=tk.X, padx=5, pady=5)

        ttk.Label(top_frame, text="Hero name:").pack(side=tk.LEFT)
        ttk.Entry(top_frame, textvariable=self.hero_name_var, width=20).pack(side=tk.LEFT, padx=5)

        ttk.Button(top_frame, text="Add Hand History Files", command=self.on_add_files).pack(side=tk.LEFT, padx=5)
        ttk.Button(top_frame, text="Parse & Analyze", command=self.on_parse_analyze).pack(side=tk.LEFT, padx=5)

        # File list
        files_frame = ttk.LabelFrame(self, text="Loaded Files")
        files_frame.pack(side=tk.TOP, fill=tk.X, padx=5, pady=5)
        self.files_listbox = tk.Listbox(files_frame, height=3)
        self.files_listbox.pack(side=tk.LEFT, fill=tk.X, expand=True)
        scrollbar = ttk.Scrollbar(files_frame, orient=tk.VERTICAL, command=self.files_listbox.yview)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.files_listbox.config(yscrollcommand=scrollbar.set)

        # Overall stats
        stats_frame = ttk.LabelFrame(self, text="Overall Stats")
        stats_frame.pack(side=tk.TOP, fill=tk.X, padx=5, pady=5)

        self.label_hands = ttk.Label(stats_frame, text="Hands: 0")
        self.label_vpip = ttk.Label(stats_frame, text="VPIP: 0 (0.0%)")
        self.label_pfr = ttk.Label(stats_frame, text="PFR: 0 (0.0%)")
        self.label_bb100 = ttk.Label(stats_frame, text="Winrate: 0.00 bb/100")

        self.label_hands.pack(side=tk.LEFT, padx=10)
        self.label_vpip.pack(side=tk.LEFT, padx=10)
        self.label_pfr.pack(side=tk.LEFT, padx=10)
        self.label_bb100.pack(side=tk.LEFT, padx=10)

        # Notebook for views
        notebook = ttk.Notebook(self)
        notebook.pack(side=tk.TOP, fill=tk.BOTH, expand=True, padx=5, pady=5)

        # Tab 1: Hole cards & charts
        self.tab_holecards = ttk.Frame(notebook)
        notebook.add(self.tab_holecards, text="Hole Cards & Charts")

        # Tab 2: Rig check
        self.tab_rig = ttk.Frame(notebook)
        notebook.add(self.tab_rig, text="Rig Check / Anomalies")

        self._build_holecards_tab()
        self._build_rig_tab()

    def _build_holecards_tab(self):
        # Left: list of combos
        left_frame = ttk.Frame(self.tab_holecards)
        left_frame.pack(side=tk.LEFT, fill=tk.Y, padx=5, pady=5)

        ttk.Label(left_frame, text="Hole card combos:").pack(anchor=tk.W)
        self.combo_listbox = tk.Listbox(left_frame, height=20)
        self.combo_listbox.pack(fill=tk.Y, expand=True)
        self.combo_listbox.bind("<<ListboxSelect>>", self.on_combo_selected)

        # Stats for selected combo
        self.combo_stats_label = ttk.Label(left_frame, text="Select a combo to see EV.", justify=tk.LEFT)
        self.combo_stats_label.pack(anchor=tk.W, pady=5)

        # Right: charts
        right_frame = ttk.Frame(self.tab_holecards)
        right_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=5, pady=5)

        # Matplotlib figure with 2 subplots (overall cum EV, combo EV)
        self.fig = Figure(figsize=(7, 4), dpi=100)
        self.ax_total = self.fig.add_subplot(211)
        self.ax_combo = self.fig.add_subplot(212)

        self.canvas = FigureCanvasTkAgg(self.fig, master=right_frame)
        self.canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True)

    def _build_rig_tab(self):
        frame = ttk.Frame(self.tab_rig)
        frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        instructions = (
            "Rig-check sandbox (v0.1):\n"
            "- Enter a combo like 'AA', 'KK', 'AKs', 'AQo'.\n"
            "- We'll compare its winrate vs your overall winrate using a simple z-test.\n"
            "This is *not* proof of rigging, just a statistical sanity check."
        )
        ttk.Label(frame, text=instructions, justify=tk.LEFT).pack(anchor=tk.W, pady=5)

        input_frame = ttk.Frame(frame)
        input_frame.pack(anchor=tk.W, pady=5)

        ttk.Label(input_frame, text="Test combo:").pack(side=tk.LEFT)
        self.rig_combo_var = tk.StringVar(value="AA")
        ttk.Entry(input_frame, textvariable=self.rig_combo_var, width=8).pack(side=tk.LEFT, padx=5)
        ttk.Button(input_frame, text="Run Rig Check", command=self.on_run_rig_check).pack(side=tk.LEFT, padx=5)

        self.rig_result_label = ttk.Label(frame, text="", justify=tk.LEFT)
        self.rig_result_label.pack(anchor=tk.W, pady=10)

        note = (
            "Roadmap ideas:\n"
            "- Condition on stack size (BB) and pot size.\n"
            "- Look at unlikely runouts near bubble / big pots.\n"
            "- Compare hero AA vs villain AA (where shown)."
        )
        ttk.Label(frame, text=note, justify=tk.LEFT, foreground="gray").pack(anchor=tk.W, pady=5)

    # ---------- Event handlers ----------

    def on_add_files(self):
        files = filedialog.askopenfilenames(
            title="Select Party/BetMGM hand history .txt files",
            filetypes=[("Text files", "*.txt"), ("All files", "*.*")]
        )
        if not files:
            return
        for f in files:
            if f not in self.loaded_files:
                self.loaded_files.append(f)
                self.files_listbox.insert(tk.END, f)

    def on_parse_analyze(self):
        hero = self.hero_name_var.get().strip()
        if not hero:
            messagebox.showerror("Error", "Please enter your hero name exactly as in the hand histories.")
            return
        if not self.loaded_files:
            messagebox.showerror("Error", "Please add at least one hand history file.")
            return

        raw_blocks = scan_hand_histories(self.loaded_files)
        if not raw_blocks:
            messagebox.showerror("Error", "No Party/BetMGM hands detected in the selected files.")
            return

        parsed: List[HandStats] = []
        for block in raw_blocks:
            h = parse_hand_party(block, hero)
            if h is not None:
                parsed.append(h)

        if not parsed:
            messagebox.showerror("Error", "No valid hands parsed for this hero. Check hero name and format.")
            return

        self.hands = parsed
        self.agg_stats = aggregate_stats(parsed)

        self._update_overall_stats()
        self._populate_combo_list()
        self._plot_overall_cumulative()

    def _update_overall_stats(self):
        if not self.agg_stats:
            return
        s = self.agg_stats
        self.label_hands.config(text=f"Hands: {s.total_hands}")
        self.label_vpip.config(text=f"VPIP: {s.total_vpip} ({s.vpip_pct:.1f}%)")
        self.label_pfr.config(text=f"PFR: {s.total_pfr} ({s.pfr_pct:.1f}%)")
        self.label_bb100.config(text=f"Winrate: {s.bb_per_100:.2f} bb/100")

    def _populate_combo_list(self):
        if not self.agg_stats:
            return
        self.combo_listbox.delete(0, tk.END)
        # Sort combos by strength-ish: pairs highest first, then suited, then offsuit
        combos = list(self.agg_stats.by_combo.items())
        def sort_key(item):
            combo, data = item
            # simple ranking: pair vs suited vs offsuit, plus high rank
            pair = len(combo) == 2
            suited = combo.endswith("s")
            r1 = combo[0]
            r2 = combo[1]
            return (
                0 if pair else 1 if suited else 2,
                -RANK_ORDER.index(r1),
                -RANK_ORDER.index(r2),
            )
        combos.sort(key=sort_key)
        for combo, data in combos:
            hands = data["hands"]
            avg_bb = data["profit_bb"] / hands if hands else 0.0
            self.combo_listbox.insert(tk.END, f"{combo:3s}  ({hands:3d} hands, {avg_bb*100:.1f} bb/100)")

    def _plot_overall_cumulative(self):
        if not self.hands:
            return
        # cumulative profit in bb across all hands (in file order)
        cum = []
        total = 0.0
        for h in self.hands:
            if h.stake_bb <= 0:
                continue
            delta_bb = h.net_profit_chips / h.stake_bb
            total += delta_bb
            cum.append(total)

        self.ax_total.clear()
        self.ax_total.set_title("Cumulative profit (all hands)")
        self.ax_total.set_xlabel("Hand index")
        self.ax_total.set_ylabel("Profit (bb)")
        self.ax_total.plot(range(1, len(cum) + 1), cum)
        self.canvas.draw()

        # Clear combo plot until selection
        self.ax_combo.clear()
        self.ax_combo.set_title("Selected combo cumulative profit")
        self.ax_combo.set_xlabel("Hand index")
        self.ax_combo.set_ylabel("Profit (bb)")
        self.canvas.draw()

    def on_combo_selected(self, event):
        if not self.agg_stats or not self.hands:
            return
        selection = self.combo_listbox.curselection()
        if not selection:
            return
        idx = selection[0]
        line = self.combo_listbox.get(idx)
        combo = line.split()[0]  # first token is combo like 'AA', 'AKs'
        combo_stats = get_combo_stats(self.agg_stats, combo)
        if not combo_stats:
            self.combo_stats_label.config(text=f"No stats for {combo}.")
            return

        hands = combo_stats["hands"]
        avg_per_hand = (combo_stats["profit_bb"] / hands) if hands else 0.0
        vpip_pct = 100.0 * combo_stats["vpip_count"] / hands if hands else 0.0
        pfr_pct = 100.0 * combo_stats["pfr_count"] / hands if hands else 0.0

        text = (
            f"Combo: {combo}\n"
            f"Hands: {hands}\n"
            f"EV: {avg_per_hand*100:.2f} bb/100\n"
            f"VPIP: {vpip_pct:.1f}% | PFR: {pfr_pct:.1f}%"
        )
        self.combo_stats_label.config(text=text)

        # Cumulative graph for this combo only
        per_hand_cum = []
        total = 0.0
        idxs = []
        for i, h in enumerate(self.hands, start=1):
            if not h.hero_hole_cards or h.stake_bb <= 0:
                continue
            if canonical_combo(h.hero_hole_cards) != combo:
                continue
            delta_bb = h.net_profit_chips / h.stake_bb
            total += delta_bb
            per_hand_cum.append(total)
            idxs.append(i)

        self.ax_combo.clear()
        self.ax_combo.set_title(f"Cumulative profit for {combo}")
        self.ax_combo.set_xlabel("Global hand index")
        self.ax_combo.set_ylabel("Profit (bb)")
        if idxs:
            self.ax_combo.plot(idxs, per_hand_cum, marker="o")
        self.canvas.draw()

    def on_run_rig_check(self):
        if not self.agg_stats or not self.hands:
            messagebox.showerror("Error", "Parse hands first.")
            return
        combo = self.rig_combo_var.get().strip().upper()
        if not combo:
            messagebox.showerror("Error", "Enter a combo like 'AA', 'AKs', 'AQo'.")
            return

        # Normalize user input slightly (allow 'AK' => 'AKo' ambiguous; we keep as is if in dict)
        if combo not in self.agg_stats.by_combo:
            # if user typed "AA ", etc.
            combo = combo.replace(" ", "")
        if combo not in self.agg_stats.by_combo:
            messagebox.showinfo("Rig check", f"No hands found for combo '{combo}'.")
            self.rig_result_label.config(text="")
            return

        res = z_test_vs_baseline(self.hands, combo, self.agg_stats.bb_per_100)
        if not res:
            self.rig_result_label.config(
                text=f"Not enough data for {combo} to run a statistical check (need at least ~5 hands with variance)."
            )
            return

        n = res["n"]
        mean_bb100 = res["mean_combo_bb_per_100"]
        baseline = res["baseline_bb_per_100"]
        z = res["z"]
        p = res["p_two_sided"]

        verdict = ""
        if p < 0.01:
            verdict = "This deviation is *very* unlikely by random chance (p < 0.01)."
        elif p < 0.05:
            verdict = "This deviation is statistically significant at the 5% level."
        else:
            verdict = "This deviation is within what we'd expect from normal variance."

        text = (
            f"Rig check for {combo}:\n"
            f"- Hands with {combo}: {n}\n"
            f"- {combo} winrate: {mean_bb100:.2f} bb/100\n"
            f"- Overall winrate: {baseline:.2f} bb/100\n"
            f"- z-score: {z:.2f}\n"
            f"- Approx two-sided p-value: {p:.3f}\n\n"
            f"{verdict}\n\n"
            "⚠️ Important: This is a variance sanity check, not proof of rigging. "
            "Poker has huge variance, especially for rare hands like AA."
        )
        self.rig_result_label.config(text=text)


# =========================
#   Main entry
# =========================

if __name__ == "__main__":
    app = HandHistoryAnalyzerApp()
    app.mainloop()
