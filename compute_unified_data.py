"""
================================================================================
COMPUTE UNIFIED DATA
================================================================================

!!! WARNING: REMOVE YOUTUBE_API_KEY BEFORE MAKING THIS CODE PUBLIC !!!

PURPOSE:
    Combines six computation modules into one:
    - compute_display.py  (display data for main dashboard)
    - compute_momentum.py (velocity/momentum analysis)
    - compute_clutch.py   (clutch index calculations)
    - WP swings           (win probability swing analysis from ESPN data)
    - YouTube links       (video clips for top WP swings)
    - Game excitement     (entropy integral for game tightness)

INPUT:
    - raw_state.json      (from update_raw.py)
    - nba_pbp.db          (for momentum + clutch)
    - espn_wp.db          (for WP swings + excitement)
    - player_stats.db     (for player GP, optional)
    - YOUTUBE_API_KEY     (environment variable, optional - for YouTube search)

OUTPUT:
    unified_display.json  - Single JSON with all data:
        - Team data at top level (from display_data)
        - _league, _clusters, _timeout_rankings (from display_data)
        - _momentum (entire momentum analysis)
        - _clutch_index (entire clutch index analysis)
        - _wp_swings (win probability swing analysis)
        - _wp_swings_youtube (YouTube video links for top 30 swings)
        - _game_excitement (entropy integral for game excitement ranking)

DATA SECTIONS:
    _wp_swings:
        Identifies the biggest win probability swings from actual basketball
        plays. Only "makes" and "blocks" are counted - administrative events
        like "end of quarter", "timeout", "substitution" are excluded.
        
        Structure:
            meta: {top_n, filter, source}
            swings: [
                {
                    rank, wp_delta, abs_delta, home_wp_after,
                    play_text, play_type, player_name,
                    period, elapsed, time_display, score_at_play,
                    espn_game_id, nba_game_id, date,
                    home_team, away_team, home_nba_team_id, away_nba_team_id,
                    final_score, matchup, benefited_team
                }, ...
            ]
            player_leaderboard: [
                {player, clutch_plays, weighted_score, total_swing, avg_swing, max_swing, top_plays}, ...
            ]
        
        WP delta is calculated as: current_play_wp - previous_play_wp
        Positive delta = home team benefited
        Negative delta = away team benefited
        
        Player leaderboard uses decaying weights (0.75^n) so peak performance
        matters more than volume. A single 0.9 swing beats three 0.3 swings.
    
    _wp_swings_youtube:
        YouTube video links for top 30 WP swings. Searched incrementally -
        existing entries are cached, only new swings trigger API calls.
        
        Structure:
            meta: {description, count, source}
            plays: [
                {
                    rank, wp_delta, wp_before, wp_after,
                    date, matchup ("AWAY vs HOME"), home_team, away_team,
                    play_text, player, period, time_display,
                    score_at_play, final_score, benefited_team,
                    youtube_id, youtube_url, youtube_title, youtube_channel,
                    espn_game_id, nba_game_id
                }, ...
            ]
        
        YouTube search uses query: "{player} game winner {home_team} {away_team} {month} {year}"
        Results scored by: channel trust (NBA=50pts), player name in title (+30),
        "game winner" keywords (+20), penalize full game videos (-10).
        
        API cost: 100 units per search, 10,000 units/day free tier.
        Set YOUTUBE_API_KEY env var to enable. Without it, existing data preserved.

    _game_excitement:
        Game excitement/tightness measured by integrating Shannon entropy over time.
        
        Formula: ∫ H(wp(t)) dt where H(p) = -p*log2(p) - (1-p)*log2(1-p)
        
        H is maximized at wp=0.5 (H=1 bit, maximum uncertainty)
        H is minimized at wp=0 or 1 (H=0, game decided)
        
        The integral (in bit-minutes) measures total "suspense" over the game.
        High values = tight games that stayed close throughout
        Low values = blowouts decided early
        
        Structure:
            meta: {description, formula, units, interpretation, source}
            games: [
                {
                    rank, espn_game_id, nba_game_id,
                    date, matchup, final_score,
                    excitement_raw (bit-minutes),
                    excitement_norm (0-1 scale, normalized by game length),
                    avg_entropy (mean bits),
                    time_close (minutes with wp in [0.4, 0.6]),
                    lead_changes (times wp crossed 0.5),
                    game_length (minutes),
                    max_entropy_time (when game was most uncertain),
                    home_team, away_team
                }, ...
            ]

NOTES:
    - Original files preserved: compute_display.py, compute_momentum.py, compute_clutch.py
    - No data loss - all fields preserved
    - Key clashes avoided by nesting momentum/clutch/wp_swings under _ prefixed keys
    - ESPN game IDs are linked to NBA game IDs via espn_wp.db mapping

================================================================================
"""

import sqlite3
import json
import numpy as np
from datetime import datetime
from collections import defaultdict, Counter

# Optional sklearn for clustering (graceful fallback if not installed)
try:
    from sklearn.cluster import KMeans
    from sklearn.decomposition import PCA
    from sklearn.preprocessing import StandardScaler
    SKLEARN_AVAILABLE = True
except ImportError:
    SKLEARN_AVAILABLE = False
    print("Warning: sklearn not installed. Game clustering will be disabled.")

# Optional scipy for momentum smoothing
try:
    from scipy.ndimage import gaussian_filter1d
    SCIPY_AVAILABLE = True
except ImportError:
    SCIPY_AVAILABLE = False
    print("Warning: scipy not installed. Momentum smoothing will be disabled.")

# =============================================================================
# CONFIGURATION
# =============================================================================

DB_PATH = "nba_pbp.db"
RAW_STATE_PATH = "raw_state.json"
OUTPUT_PATH = "unified_display.json"

# Team mappings (unified)
TEAMS = {
    "ATL": 1610612737, "BOS": 1610612738, "BKN": 1610612751, "CHA": 1610612766,
    "CHI": 1610612741, "CLE": 1610612739, "DAL": 1610612742, "DEN": 1610612743,
    "DET": 1610612765, "GSW": 1610612744, "HOU": 1610612745, "IND": 1610612754,
    "LAC": 1610612746, "LAL": 1610612747, "MEM": 1610612763, "MIA": 1610612748,
    "MIL": 1610612749, "MIN": 1610612750, "NOP": 1610612740, "NYK": 1610612752,
    "OKC": 1610612760, "ORL": 1610612753, "PHI": 1610612755, "PHX": 1610612756,
    "POR": 1610612757, "SAC": 1610612758, "SAS": 1610612759, "TOR": 1610612761,
    "UTA": 1610612762, "WAS": 1610612764
}

TEAM_ID_TO_ABBREV = {v: k for k, v in TEAMS.items()}

# ESPN uses different abbreviations than NBA for some teams
ESPN_TO_NBA = {
    "ATL": "ATL", "BKN": "BKN", "BOS": "BOS", "CHA": "CHA",
    "CHI": "CHI", "CLE": "CLE", "DAL": "DAL", "DEN": "DEN",
    "DET": "DET", "GS": "GSW", "HOU": "HOU", "IND": "IND",
    "LAC": "LAC", "LAL": "LAL", "MEM": "MEM", "MIA": "MIA",
    "MIL": "MIL", "MIN": "MIN", "NO": "NOP", "NY": "NYK",
    "OKC": "OKC", "ORL": "ORL", "PHI": "PHI", "PHX": "PHX",
    "POR": "POR", "SAC": "SAC", "SA": "SAS", "TOR": "TOR",
    "UTAH": "UTA", "WSH": "WAS",
}

TEAM_COLORS = {
    "ATL": "#E03A3E", "BOS": "#007A33", "BKN": "#FFFFFF", "CHA": "#1D8CAB",
    "CHI": "#CE1141", "CLE": "#860038", "DAL": "#00538C", "DEN": "#FEC524",
    "DET": "#C8102E", "GSW": "#1D428A", "HOU": "#CE1141", "IND": "#FDBB30",
    "LAC": "#C8102E", "LAL": "#552583", "MEM": "#5D76A9", "MIA": "#98002E",
    "MIL": "#00471B", "MIN": "#236192", "NOP": "#C8102E", "NYK": "#F58426",
    "OKC": "#007AC1", "ORL": "#0077C0", "PHI": "#006BB6", "PHX": "#E56020",
    "POR": "#E03A3E", "SAC": "#5A2D81", "SAS": "#C4CED4", "TOR": "#CE1141",
    "UTA": "#4B7AB3", "WAS": "#E31837"
}

# Momentum parameters
MOMENTUM_FORWARD_WINDOW = 60   # Look 60 seconds ahead
MOMENTUM_SAMPLE_INTERVAL = 10  # Sample every 10 seconds
MOMENTUM_MARGIN_RANGE = list(range(-25, 26))  # -25 to +25
MOMENTUM_SMOOTH_SIGMA = 2      # Gaussian smoothing sigma

# Clutch index parameters
CLUTCH_ALPHA = 0.3   # Possession bonus when trailing team has ball
CLUTCH_BETA = 1.0    # Denominator offset
CLUTCH_GAMMA = 0.15  # Lead change multiplier

# =============================================================================
# SHARED HELPER FUNCTIONS
# =============================================================================

def parse_clock(clock_str):
    """Parse NBA clock string like 'PT05M30.00S' to seconds remaining."""
    if not clock_str or not isinstance(clock_str, str):
        return 0
    c = clock_str.replace("PT", "").replace("S", "")
    if "M" in c:
        parts = c.split("M")
        return int(parts[0]) * 60 + float(parts[1])
    return float(c)


def to_elapsed(period, clock_str):
    """Convert period and clock to elapsed seconds from game start."""
    remaining = parse_clock(clock_str)
    if period <= 4:
        return int((period - 1) * 720 + (720 - remaining))
    else:
        return int(2880 + (period - 5) * 300 + (300 - remaining))


# =============================================================================
# DISPLAY DATA FUNCTIONS (from compute_display.py)
# =============================================================================

def percentile_from_histogram(hist, p):
    """Compute percentile from a histogram {margin_str: count}."""
    if not hist:
        return 0
    
    total = sum(hist.values())
    if total == 0:
        return 0
    
    target = total * p / 100
    cumsum = 0
    
    for margin in sorted(int(k) for k in hist.keys()):
        cumsum += hist[str(margin)]
        if cumsum >= target:
            return margin
    
    return max(int(k) for k in hist.keys())


def mean_from_histogram(hist):
    """Compute mean from a histogram {margin_str: count}."""
    if not hist:
        return 0
    
    total = sum(hist.values())
    if total == 0:
        return 0
    
    weighted_sum = sum(int(m) * c for m, c in hist.items())
    return weighted_sum / total


def min_from_histogram(hist):
    """Get minimum margin from histogram."""
    if not hist:
        return 0
    return min(int(k) for k in hist.keys())


def max_from_histogram(hist):
    """Get maximum margin from histogram."""
    if not hist:
        return 0
    return max(int(k) for k in hist.keys())


def compute_lead_deficit_from_hist(period_hist):
    """Compute avg_lead and avg_deficit from a period's histogram data."""
    if not period_hist:
        return 0, 0
    
    means = []
    for elapsed_str, hist in period_hist.items():
        if hist:
            mean = mean_from_histogram(hist)
            means.append(mean)
    
    if not means:
        return 0, 0
    
    avg_lead = max(means)
    avg_deficit = min(means)
    return avg_lead, avg_deficit


def compute_diff_array(margin_hist, leading_count, elapsed_range):
    """Compute diff array from margin histogram and leading counts."""
    diff = []
    
    for e in elapsed_range:
        e_str = str(e)
        hist = margin_hist.get(e_str, {})
        lead_count = leading_count.get(e_str, 0)
        
        if hist:
            total = sum(hist.values())
            mean = round(mean_from_histogram(hist), 2)
            p25 = round(percentile_from_histogram(hist, 25), 2)
            p75 = round(percentile_from_histogram(hist, 75), 2)
            p_min = round(min_from_histogram(hist), 2)
            p_max = round(max_from_histogram(hist), 2)
            leading_pct = round(lead_count / total * 100, 1) if total > 0 else 0
            
            diff.append([e, mean, p25, p75, leading_pct, p_min, p_max])
    
    return diff


def compute_lineups(player_counts, elapsed_keys, player_names):
    """Convert player frequency counts to top 5 players per elapsed time."""
    result = {}
    
    for key in elapsed_keys:
        key_str = str(key)
        counts = player_counts.get(key_str, {})
        
        if counts:
            top5 = sorted(counts.items(), key=lambda x: -x[1])[:5]
            
            lineup = []
            for pid_str, _ in top5:
                pid = int(pid_str)
                name = player_names.get(str(pid), f"Player {pid}")
                lineup.append([pid, name])
            
            result[key_str] = lineup
    
    return result


def compute_period_stats(diff_array, game_count, wins, losses, ties=0, avg_lead=None, avg_deficit=None):
    """Compute period statistics from diff array."""
    if not diff_array:
        return {
            "diff": [],
            "games": game_count,
            "wins": wins,
            "losses": losses,
            "ties": ties,
            "margin": 0,
            "avg_lead": 0,
            "avg_deficit": 0
        }
    
    final_margin = diff_array[-1][1]
    
    if avg_lead is None:
        leads = [d[1] for d in diff_array if d[1] > 0]
        avg_lead = np.mean(leads) if leads else 0
    if avg_deficit is None:
        deficits = [d[1] for d in diff_array if d[1] < 0]
        avg_deficit = np.mean(deficits) if deficits else 0
    
    return {
        "diff": diff_array,
        "games": game_count,
        "wins": wins,
        "losses": losses,
        "ties": ties,
        "margin": round(final_margin, 2),
        "avg_lead": round(avg_lead, 2),
        "avg_deficit": round(avg_deficit, 2)
    }


def compute_periods(team_raw, player_names):
    """Compute periods structure with all period/half/quarter breakdowns."""
    periods = {}
    
    period_defs = {
        "all": (0, 2880, False),
        "1":   (0, 720, False),
        "2":   (720, 720, True),
        "3":   (1440, 720, True),
        "4":   (2160, 720, True),
        "1H":  (0, 1440, False),
        "2H":  (1440, 1440, True)
    }
    
    margin_hist = team_raw["margin_hist"]
    leading_count = team_raw["leading_count"]
    game_count = team_raw["game_count"]
    
    for period_name, (start, duration, needs_baseline) in period_defs.items():
        end = start + duration
        
        if needs_baseline:
            baseline_hist = margin_hist.get(str(start), {})
            if not baseline_hist:
                periods[period_name] = compute_period_stats([], game_count, team_raw["wins"], team_raw["losses"], ties=0)
                continue
            
            rel_margin_hist = {}
            rel_leading_count = {}
            
            for abs_e in range(start, end + 1, 10):
                rel_e = abs_e - start
                abs_hist = margin_hist.get(str(abs_e), {})
                if not abs_hist:
                    continue
                rel_margin_hist[str(rel_e)] = abs_hist
                rel_leading_count[str(rel_e)] = leading_count.get(str(abs_e), 0)
            
            baseline_mean = mean_from_histogram(baseline_hist) if baseline_hist else 0
            
            shifted_hist = {}
            shifted_leading = {}
            for rel_e_str, hist in rel_margin_hist.items():
                shifted_hist[rel_e_str] = {}
                lead_count = 0
                for margin_str, count in hist.items():
                    new_margin = int(margin_str) - int(baseline_mean)
                    shifted_hist[rel_e_str][str(new_margin)] = count
                    if new_margin > 0:
                        lead_count += count
                shifted_leading[rel_e_str] = lead_count
            
            elapsed_range = list(range(0, duration + 1, 10))
            diff_array = compute_diff_array(shifted_hist, shifted_leading, elapsed_range)
            
        else:
            period_hist = {k: v for k, v in margin_hist.items() 
                           if start <= int(k) <= end}
            period_leading = {k: v for k, v in leading_count.items() 
                              if start <= int(k) <= end}
            
            elapsed_range = list(range(start, end + 1, 10))
            diff_array = compute_diff_array(period_hist, period_leading, elapsed_range)
        
        ps = team_raw.get("period_stats", {}).get(period_name, {})
        period_wins = ps.get("wins", team_raw["wins"] if period_name == "all" else 0)
        period_losses = ps.get("losses", team_raw["losses"] if period_name == "all" else 0)
        period_ties = ps.get("ties", 0)
        max_lead_sum = ps.get("max_lead_sum", team_raw.get("max_lead_sum", 0))
        min_margin_sum = ps.get("min_margin_sum", team_raw.get("min_margin_sum", 0))
        period_game_count = ps.get("game_count", game_count)
        
        avg_lead = max_lead_sum / period_game_count if period_game_count > 0 else 0
        avg_deficit = min_margin_sum / period_game_count if period_game_count > 0 else 0
        
        periods[period_name] = compute_period_stats(
            diff_array,
            game_count,
            period_wins,
            period_losses,
            ties=period_ties,
            avg_lead=avg_lead,
            avg_deficit=avg_deficit
        )
    
    total_ot_diff = team_raw.get("total_ot_diff", 0)
    if game_count > 0 and "all" in periods and periods["all"]["diff"]:
        ot_contribution = total_ot_diff / game_count
        diff_array = periods["all"]["diff"]
        if diff_array:
            last_idx = len(diff_array) - 1
            diff_array[last_idx][1] = round(diff_array[last_idx][1] + ot_contribution, 2)
            diff_array[last_idx][2] = round(diff_array[last_idx][2] + ot_contribution, 2)
            diff_array[last_idx][3] = round(diff_array[last_idx][3] + ot_contribution, 2)
            periods["all"]["margin"] = diff_array[last_idx][1]
    
    # OT data - NOW WITH DIFF ARRAY FROM MARGIN_HIST
    ot_data = team_raw.get("ot", {})
    ot_games = ot_data.get("game_count", 0)
    
    ot_ps = team_raw.get("period_stats", {}).get("OT", {})
    ot_max_lead_sum = ot_ps.get("max_lead_sum", 0)
    ot_min_margin_sum = ot_ps.get("min_margin_sum", 0)
    ot_ps_game_count = ot_ps.get("game_count", ot_games)
    
    if ot_games > 0:
        ot_margin = ot_data.get("margin_sum", 0) / ot_games
        ot_avg_lead = ot_max_lead_sum / ot_ps_game_count if ot_ps_game_count > 0 else 0
        ot_avg_deficit = ot_min_margin_sum / ot_ps_game_count if ot_ps_game_count > 0 else 0
        
        # Build OT diff array from margin_hist (like other periods)
        ot_margin_hist = ot_data.get("margin_hist", {})
        ot_leading_count = ot_data.get("leading_count", {})
        ot_elapsed_range = list(range(0, 301, 10))  # 0-300 seconds (5 min OT)
        ot_diff_array = compute_diff_array(ot_margin_hist, ot_leading_count, ot_elapsed_range)
        
        periods["OT"] = {
            "diff": ot_diff_array,
            "games": ot_games,
            "wins": ot_ps.get("wins", ot_data.get("wins", 0)),
            "losses": ot_ps.get("losses", ot_data.get("losses", 0)),
            "ties": ot_ps.get("ties", 0),
            "margin": round(ot_margin, 2),
            "avg_lead": round(ot_avg_lead, 2),
            "avg_deficit": round(ot_avg_deficit, 2)
        }
    else:
        periods["OT"] = {"diff": [], "games": 0, "wins": 0, "losses": 0, "ties": 0, "margin": 0, "avg_lead": 0, "avg_deficit": 0}
    
    return periods


def compute_filter_periods(filter_raw, ot_raw, player_names):
    """Compute periods structure for a filter (vs_good or vs_bad)."""
    periods = {}
    
    period_defs = {
        "all": (0, 2880, False),
        "1":   (0, 720, False),
        "2":   (720, 720, True),
        "3":   (1440, 720, True),
        "4":   (2160, 720, True),
        "1H":  (0, 1440, False),
        "2H":  (1440, 1440, True)
    }
    
    margin_hist = filter_raw.get("margin_hist", {})
    leading_count = filter_raw.get("leading_count", {})
    game_count = filter_raw.get("game_count", 0)
    
    for period_name, (start, duration, needs_baseline) in period_defs.items():
        end = start + duration
        
        if needs_baseline:
            baseline_hist = margin_hist.get(str(start), {})
            if not baseline_hist:
                periods[period_name] = compute_period_stats([], game_count, filter_raw.get("wins", 0), filter_raw.get("losses", 0), ties=0)
                continue
            
            rel_margin_hist = {}
            rel_leading_count = {}
            
            for abs_e in range(start, end + 1, 10):
                rel_e = abs_e - start
                abs_hist = margin_hist.get(str(abs_e), {})
                if not abs_hist:
                    continue
                rel_margin_hist[str(rel_e)] = abs_hist
                rel_leading_count[str(rel_e)] = leading_count.get(str(abs_e), 0)
            
            baseline_mean = mean_from_histogram(baseline_hist) if baseline_hist else 0
            
            shifted_hist = {}
            shifted_leading = {}
            for rel_e_str, hist in rel_margin_hist.items():
                shifted_hist[rel_e_str] = {}
                lead_count = 0
                for margin_str, count in hist.items():
                    new_margin = int(margin_str) - int(baseline_mean)
                    shifted_hist[rel_e_str][str(new_margin)] = count
                    if new_margin > 0:
                        lead_count += count
                shifted_leading[rel_e_str] = lead_count
            
            elapsed_range = list(range(0, duration + 1, 10))
            diff_array = compute_diff_array(shifted_hist, shifted_leading, elapsed_range)
            
            avg_lead, avg_deficit = compute_lead_deficit_from_hist(shifted_hist)
        else:
            period_hist = {k: v for k, v in margin_hist.items() 
                           if start <= int(k) <= end}
            period_leading = {k: v for k, v in leading_count.items() 
                              if start <= int(k) <= end}
            
            elapsed_range = list(range(start, end + 1, 10))
            diff_array = compute_diff_array(period_hist, period_leading, elapsed_range)
            
            avg_lead, avg_deficit = compute_lead_deficit_from_hist(period_hist)
        
        periods[period_name] = compute_period_stats(
            diff_array,
            game_count,
            filter_raw.get("wins", 0),
            filter_raw.get("losses", 0),
            ties=0,
            avg_lead=avg_lead,
            avg_deficit=avg_deficit
        )
    
    total_ot_diff = filter_raw.get("total_ot_diff", 0)
    if game_count > 0 and "all" in periods and periods["all"]["diff"]:
        ot_contribution = total_ot_diff / game_count
        diff_array = periods["all"]["diff"]
        if diff_array:
            last_idx = len(diff_array) - 1
            diff_array[last_idx][1] = round(diff_array[last_idx][1] + ot_contribution, 2)
            diff_array[last_idx][2] = round(diff_array[last_idx][2] + ot_contribution, 2)
            diff_array[last_idx][3] = round(diff_array[last_idx][3] + ot_contribution, 2)
            periods["all"]["margin"] = diff_array[last_idx][1]
    
    # OT data - NOW WITH DIFF ARRAY FROM MARGIN_HIST
    ot_games = ot_raw.get("game_count", 0)
    if ot_games > 0:
        ot_margin = ot_raw.get("margin_sum", 0) / ot_games
        ot_avg_lead = ot_raw.get("max_lead_sum", 0) / ot_games
        ot_avg_deficit = ot_raw.get("min_margin_sum", 0) / ot_games
        
        # Build OT diff array from margin_hist
        ot_margin_hist = ot_raw.get("margin_hist", {})
        ot_leading_count = ot_raw.get("leading_count", {})
        ot_elapsed_range = list(range(0, 301, 10))
        ot_diff_array = compute_diff_array(ot_margin_hist, ot_leading_count, ot_elapsed_range)
        
        periods["OT"] = {
            "diff": ot_diff_array,
            "games": ot_games,
            "wins": ot_raw.get("wins", 0),
            "losses": ot_raw.get("losses", 0),
            "ties": 0,
            "margin": round(ot_margin, 2),
            "avg_lead": round(ot_avg_lead, 2),
            "avg_deficit": round(ot_avg_deficit, 2)
        }
    else:
        periods["OT"] = {"diff": [], "games": 0, "wins": 0, "losses": 0, "ties": 0, "margin": 0, "avg_lead": 0, "avg_deficit": 0}
    
    return periods


def compute_clutch_display(clutch_raw, player_names, clutch_stats=None):
    """
    Compute clutch data structure for display.
    NOTE: This is display's clutch (margin trajectory), NOT clutch_index.
    """
    clutch_elapsed = list(range(0, 301, 10))
    
    margin_hist = clutch_raw.get("margin_hist", {})
    leading_count = clutch_raw.get("leading_count", {})
    
    diff_array = compute_diff_array(margin_hist, leading_count, clutch_elapsed)
    
    game_count = clutch_raw.get("game_count", 0)
    wins = clutch_raw.get("wins", 0)
    losses = clutch_raw.get("losses", 0)
    ot_games = clutch_raw.get("ot_games", 0)
    ot_diff_sum = clutch_raw.get("ot_diff_sum", 0)
    
    ot_contribution = 0
    if ot_games > 0 and game_count > 0:
        avg_ot_diff = ot_diff_sum / ot_games
        ot_contribution = avg_ot_diff * ot_games / game_count
    
    if diff_array and len(diff_array) > 0:
        last_idx = len(diff_array) - 1
        diff_array[last_idx][1] = round(diff_array[last_idx][1] + ot_contribution, 2)
        diff_array[last_idx][2] = round(diff_array[last_idx][2] + ot_contribution, 2)
        diff_array[last_idx][3] = round(diff_array[last_idx][3] + ot_contribution, 2)
        if game_count > 0:
            diff_array[last_idx][4] = round(wins / game_count * 100, 1)
    
    final_margin = diff_array[-1][1] if diff_array else 0
    
    if clutch_stats and clutch_stats.get("game_count", 0) > 0:
        cs_game_count = clutch_stats["game_count"]
        avg_lead = clutch_stats.get("max_lead_sum", 0) / cs_game_count
        avg_deficit = clutch_stats.get("min_margin_sum", 0) / cs_game_count
        ties = clutch_stats.get("ties", 0)
    else:
        avg_lead, avg_deficit = compute_lead_deficit_from_hist(margin_hist)
        ties = 0
    
    return {
        "diff": diff_array,
        "games": game_count,
        "wins": wins,
        "losses": losses,
        "ties": ties,
        "margin": round(final_margin, 2),
        "avg_lead": round(avg_lead, 2),
        "avg_deficit": round(avg_deficit, 2),
        "ot_games": ot_games,
        "ot_contribution": round(ot_contribution, 2)
    }


def compute_thresholds(team_raw):
    """Compute threshold analysis."""
    threshold_games = team_raw.get("threshold_data", {}).get("games", [])
    total_games = len(threshold_games)
    
    if total_games == 0:
        return {}
    
    thresholds = {}
    
    for t in range(-25, 26):
        t_str = str(t)
        
        if t >= 0:
            games_reached = [g for g in threshold_games if g["max"] >= t]
        else:
            games_reached = [g for g in threshold_games if g["min"] <= t]
        
        frequency = len(games_reached) / total_games * 100
        
        total_time = sum(g["time_at"].get(t_str, 0) for g in threshold_games)
        total_possible = total_games * 2881
        time_pct = total_time / total_possible * 100 if total_possible > 0 else 0
        
        if games_reached:
            wins = sum(1 for g in games_reached if g["won"])
            win_pct = wins / len(games_reached) * 100
        else:
            win_pct = None
        
        thresholds[t_str] = {
            "frequency": round(frequency, 1),
            "time": round(time_pct, 2),
            "win_pct": round(win_pct, 1) if win_pct is not None else None
        }
    
    return thresholds


def compute_runs(team_raw):
    """Compute runs analysis."""
    runs_raw = team_raw.get("runs", {})
    runs = {}
    
    for duration in ["1min", "3min", "6min", "quarter", "half"]:
        data = runs_raw.get(duration, {"best_sum": 0, "worst_sum": 0, "game_count": 0})
        game_count = data.get("game_count", 0)
        
        if game_count > 0:
            avg_best = data["best_sum"] / game_count
            avg_worst = data["worst_sum"] / game_count
        else:
            avg_best = 0
            avg_worst = 0
        
        runs[duration] = {
            "avg_best": round(avg_best, 1),
            "avg_worst": round(avg_worst, 1),
            "max_best": round(data.get("max_best", 0), 0),
            "max_worst": round(data.get("max_worst", 0), 0)
        }
    
    return runs


def compute_burst_freq(team_raw):
    """Compute burst frequency for scatter plot."""
    burst_freq_raw = team_raw.get("burst_freq", {})
    game_count = team_raw.get("game_count", 0)
    
    if game_count == 0:
        return {}
    
    burst_freq = {}
    for window_name in ["1min", "3min", "6min"]:
        burst_freq[window_name] = {}
        window_data = burst_freq_raw.get(window_name, {})
        
        for thresh_str, data in window_data.items():
            gen_avg = data.get("gen_sum", 0) / game_count
            allowed_avg = data.get("allowed_sum", 0) / game_count
            
            burst_freq[window_name][thresh_str] = {
                "gen": round(gen_avg, 2),
                "allowed": round(allowed_avg, 2)
            }
    
    return burst_freq


def compute_lead_changes(team_raw):
    """Compute lead changes average and standard deviation."""
    lc_raw = team_raw.get("lead_changes", {})
    total = lc_raw.get("total", 0)
    sum_sq = lc_raw.get("sum_sq", 0)
    game_count = lc_raw.get("game_count", 0)
    
    if game_count == 0:
        return {"avg": 0, "std": 0, "games": 0}
    
    avg = total / game_count
    variance = (sum_sq / game_count) - (avg * avg)
    std = variance ** 0.5 if variance > 0 else 0
    
    return {
        "avg": round(avg, 2),
        "std": round(std, 2),
        "games": game_count
    }


def compute_garbage_time(team_raw):
    """Compute garbage time analysis."""
    instances = team_raw.get("garbage_time", {}).get("instances", [])
    game_count = team_raw.get("game_count", 0)
    
    if not instances or game_count == 0:
        return {
            "frequency_pct": 0,
            "total_instances": 0,
            "in_wins": 0,
            "in_losses": 0,
            "successful": 0,
            "failed": 0,
            "avg_start": 0,
            "avg_duration": 0,
            "avg_garbage_diff": 0
        }
    
    total = len(instances)
    in_wins = sum(1 for i in instances if i["won"])
    in_losses = total - in_wins
    successful = sum(1 for i in instances if i["successful"])
    failed = total - successful
    
    return {
        "frequency_pct": round(total / game_count * 100, 1),
        "total_instances": total,
        "in_wins": in_wins,
        "in_losses": in_losses,
        "successful": successful,
        "failed": failed,
        "avg_start": round(np.mean([i["start_min"] for i in instances]), 1),
        "avg_duration": round(np.mean([i["duration"] for i in instances]), 1),
        "avg_garbage_diff": round(np.mean([i["diff"] for i in instances]), 1)
    }


def compute_comeback_blown(team_raw):
    """Compute comeback wins and blown lead losses."""
    comeback_raw = team_raw.get("comeback", {})
    blown_raw = team_raw.get("blown_lead", {})
    
    comeback_games = len(comeback_raw.get("games", []))
    comeback_deficit_sum = comeback_raw.get("worst_deficit_sum", 0)
    
    blown_games = len(blown_raw.get("games", []))
    blown_lead_sum = blown_raw.get("best_lead_sum", 0)
    
    comeback = {
        "games": comeback_games,
        "avg_worst_deficit": round(comeback_deficit_sum / comeback_games, 1) if comeback_games > 0 else 0,
        "max_deficit": comeback_raw.get("max_deficit", 0),
        "wins_without_trailing": comeback_raw.get("wins_without_trailing", 0)
    }
    
    blown_lead = {
        "games": blown_games,
        "avg_best_lead": round(blown_lead_sum / blown_games, 1) if blown_games > 0 else 0,
        "max_lead": blown_raw.get("max_lead", 0),
        "losses_without_leading": blown_raw.get("losses_without_leading", 0)
    }
    
    return comeback, blown_lead


def compute_checkpoints(team_raw):
    """Compute margin at checkpoints."""
    checkpoints_raw = team_raw.get("checkpoints", {})
    checkpoints = {}
    
    for cp in [6, 12, 18, 24, 30, 36, 42, 48]:
        cp_str = str(cp)
        data = checkpoints_raw.get(cp_str, {"margin_sum": 0, "game_count": 0})
        
        if data["game_count"] > 0:
            avg = data["margin_sum"] / data["game_count"]
        else:
            avg = 0
        
        checkpoints[cp] = round(avg, 1)
    
    final_data = checkpoints_raw.get("final", {"margin_sum": 0, "game_count": 0})
    if final_data["game_count"] > 0:
        checkpoints["final"] = round(final_data["margin_sum"] / final_data["game_count"], 1)
    else:
        checkpoints["final"] = 0
    
    return checkpoints


def compute_win_prob(team_raw):
    """Compute win probability heatmap."""
    win_prob_raw = team_raw.get("win_prob", {})
    win_prob = {}
    
    for key, data in win_prob_raw.items():
        games = data.get("games", 0)
        wins = data.get("wins", 0)
        
        if games > 0:
            pct = round(wins / games * 100, 1)
            win_prob[key] = [pct, games]
    
    return win_prob


def compute_player_activity(player_counts, game_count, player_names, player_gp=None):
    """Compute on-court percentage over time for each player."""
    if game_count == 0:
        return {}
    
    if player_gp is None:
        player_gp = {}
    
    all_players = set()
    for time_counts in player_counts.values():
        all_players.update(time_counts.keys())
    
    result = {}
    elapsed_points = sorted([int(k) for k in player_counts.keys() if k != "OT"])
    
    for pid in all_players:
        gp = player_gp.get(pid, game_count)
        if gp == 0:
            gp = game_count
        
        data = []
        for e in elapsed_points:
            count = player_counts.get(str(e), {}).get(pid, 0)
            pct = round(count / gp * 100, 1)
            pct = min(pct, 100.0)
            data.append([e, pct])
        
        result[pid] = {
            "name": player_names.get(pid, f"Player {pid}"),
            "gp": gp,
            "data": data
        }
    
    return result


def compute_team_display(team_abbrev, team_raw, player_names, player_gp=None):
    """Compute all display data for one team."""
    main_elapsed_keys = list(range(0, 2881, 10)) + ["OT"]
    clutch_elapsed_keys = list(range(0, 301, 10))
    
    comeback, blown_lead = compute_comeback_blown(team_raw)
    
    display = {
        "color": TEAM_COLORS.get(team_abbrev, "#888888"),
        "periods": compute_periods(team_raw, player_names),
        "vs_good": compute_filter_periods(
            team_raw.get("vs_good", {}),
            team_raw.get("ot_vs_good", {}),
            player_names
        ),
        "vs_bad": compute_filter_periods(
            team_raw.get("vs_bad", {}),
            team_raw.get("ot_vs_bad", {}),
            player_names
        ),
        "clutch": compute_clutch_display(
            team_raw.get("clutch", {}), 
            player_names,
            clutch_stats=team_raw.get("period_stats", {}).get("clutch", {})
        ),
        "clutch_vs_good": compute_clutch_display(team_raw.get("clutch_vs_good", {}), player_names),
        "clutch_vs_bad": compute_clutch_display(team_raw.get("clutch_vs_bad", {}), player_names),
        "lineups": compute_lineups(
            team_raw.get("lineup_counts", {}),
            main_elapsed_keys,
            player_names
        ),
        "lineups_vs_good": compute_lineups(
            team_raw.get("vs_good", {}).get("lineup_counts", {}),
            main_elapsed_keys,
            player_names
        ),
        "lineups_vs_bad": compute_lineups(
            team_raw.get("vs_bad", {}).get("lineup_counts", {}),
            main_elapsed_keys,
            player_names
        ),
        "lineups_clutch": compute_lineups(
            team_raw.get("clutch", {}).get("lineup_counts", {}),
            clutch_elapsed_keys,
            player_names
        ),
        "lineups_clutch_vs_good": compute_lineups(
            team_raw.get("clutch_vs_good", {}).get("lineup_counts", {}),
            clutch_elapsed_keys,
            player_names
        ),
        "lineups_clutch_vs_bad": compute_lineups(
            team_raw.get("clutch_vs_bad", {}).get("lineup_counts", {}),
            clutch_elapsed_keys,
            player_names
        ),
        "thresholds": compute_thresholds(team_raw),
        "runs": compute_runs(team_raw),
        "burst_freq": compute_burst_freq(team_raw),
        "timeout_analysis": team_raw.get("timeout_analysis", {}),
        "lead_changes": compute_lead_changes(team_raw),
        "garbage_time": compute_garbage_time(team_raw),
        "comeback": comeback,
        "blown_lead": blown_lead,
        "checkpoints": compute_checkpoints(team_raw),
        "win_prob": compute_win_prob(team_raw),
        "player_activity": compute_player_activity(
            team_raw.get("lineup_counts", {}),
            team_raw.get("game_count", 0),
            player_names,
            player_gp
        )
    }
    
    ot_lineup = compute_lineups(
        team_raw.get("ot", {}).get("lineup_counts", {}),
        ["OT"],
        player_names
    )
    if "OT" in ot_lineup:
        display["lineups"]["OT"] = ot_lineup["OT"]
    
    ot_lineup_vs_good = compute_lineups(
        team_raw.get("ot_vs_good", {}).get("lineup_counts", {}),
        ["OT"],
        player_names
    )
    if "OT" in ot_lineup_vs_good:
        display["lineups_vs_good"]["OT"] = ot_lineup_vs_good["OT"]
    
    ot_lineup_vs_bad = compute_lineups(
        team_raw.get("ot_vs_bad", {}).get("lineup_counts", {}),
        ["OT"],
        player_names
    )
    if "OT" in ot_lineup_vs_bad:
        display["lineups_vs_bad"]["OT"] = ot_lineup_vs_bad["OT"]
    
    return display


def compute_game_clusters(raw_state, k=5):
    """Cluster games by shape (margin progression)."""
    if not SKLEARN_AVAILABLE:
        return None
    
    game_shapes = raw_state.get("game_shapes", [])
    
    if len(game_shapes) < k:
        return None
    
    X = []
    game_info = []
    
    for g in game_shapes:
        cp = g["cp"]
        
        if g["home_won"]:
            oriented_cp = cp
        else:
            oriented_cp = [-x for x in cp]
        
        X.append(oriented_cp)
        game_info.append(g)
    
    X = np.array(X)
    
    scaler = StandardScaler()
    X_scaled = scaler.fit_transform(X)
    
    kmeans = KMeans(n_clusters=k, random_state=42, n_init=10)
    labels = kmeans.fit_predict(X_scaled)
    
    centroids_scaled = kmeans.cluster_centers_
    centroids = scaler.inverse_transform(centroids_scaled)
    
    pca = PCA(n_components=2)
    X_pca = pca.fit_transform(X_scaled)
    
    cluster_names = name_clusters(centroids)
    
    games = []
    for idx, g in enumerate(game_info):
        games.append({
            "home": g["home"],
            "away": g["away"],
            "date": g.get("date", ""),
            "cluster": int(labels[idx]),
            "pc1": round(float(X_pca[idx, 0]), 2),
            "pc2": round(float(X_pca[idx, 1]), 2),
            "home_won": g["home_won"],
            "score": g["score"],
            "lc": g["lc"],
            "max_home": int(g["max_home"]),
            "max_away": int(g["max_away"])
        })
    
    return {
        "k": k,
        "centroids": [[round(x, 1) for x in c] for c in centroids],
        "names": cluster_names,
        "games": games
    }


def name_clusters(centroids):
    """Name clusters by matching their shape characteristics."""
    k = len(centroids)
    names = [None] * k
    used = set()
    
    features = []
    for c in centroids:
        features.append({
            'start': np.mean(c[:2]),
            'mid': np.mean(c[2:5]),
            'final': c[-1],
            'min_val': min(c),
            'max_val': max(c)
        })
    
    idx = max(range(k), key=lambda i: features[i]['final'] if names[i] is None else -999)
    if features[idx]['final'] > 20:
        names[idx] = "Blowout"
        used.add(idx)
    
    idx = min(range(k), key=lambda i: features[i]['final'] if names[i] is None else 999)
    if features[idx]['final'] < 8 and idx not in used:
        names[idx] = "Nail-biter"
        used.add(idx)
    
    idx = min(range(k), key=lambda i: features[i]['mid'] if names[i] is None else 999)
    if features[idx]['mid'] < -3 and features[idx]['final'] > 0 and idx not in used:
        names[idx] = "Late comeback"
        used.add(idx)
    
    for i in range(k):
        if names[i] is None and features[i]['start'] < 0 and features[i]['mid'] > 0:
            names[i] = "Early rally"
            used.add(i)
            break
    
    for i in range(k):
        if names[i] is None and features[i]['min_val'] > 0:
            names[i] = "Controlled win"
            used.add(i)
            break
    
    fallback_names = ["Steady win", "Comfortable win", "Grinding win", "Close win", "Tight game"]
    fallback_idx = 0
    for i in range(k):
        if names[i] is None:
            names[i] = fallback_names[fallback_idx % len(fallback_names)]
            fallback_idx += 1
    
    return names


def compute_timeout_rankings(display_data):
    """Compute timeout efficiency rankings for all teams."""
    rankings = {"my_to": [], "opp_to": [], "all_to": []}
    
    for team, team_data in display_data.items():
        if team.startswith("_"):
            continue
        
        ta = team_data.get("timeout_analysis", {})
        if not ta:
            continue
        
        time_points = ta.get("time_points", [])
        if not time_points:
            continue
        
        for mode in ["my_to", "opp_to", "all_to"]:
            mode_data = ta.get(mode, {})
            curve = mode_data.get("curve", [])
            count = mode_data.get("count", 0)
            
            if not curve or count == 0:
                continue
            
            before_vals = []
            after_vals = []
            for i, t in enumerate(time_points):
                if t < 0:
                    before_vals.append(curve[i])
                elif t > 0:
                    after_vals.append(curve[i])
            
            avg_before = sum(before_vals) / len(before_vals) if before_vals else 0
            avg_after = sum(after_vals) / len(after_vals) if after_vals else 0
            
            rankings[mode].append({
                "team": team,
                "count": count,
                "avg_before": round(avg_before, 2),
                "avg_after": round(avg_after, 2),
                "recovery": round(avg_after - avg_before, 2)
            })
    
    for mode in rankings:
        rankings[mode].sort(key=lambda x: x["recovery"], reverse=True)
    
    return rankings


# =============================================================================
# MOMENTUM FUNCTIONS (from compute_momentum.py)
# =============================================================================

def momentum_get_mode(elapsed):
    """Determine which modes this time point belongs to."""
    modes = ['all_game']
    
    if elapsed < 720:
        modes.append('Q1')
    elif elapsed < 1440:
        modes.append('Q2')
    elif elapsed < 2160:
        modes.append('Q3')
    else:
        modes.append('Q4')
    
    if elapsed >= 2580:
        modes.append('clutch')
    
    return modes


def compute_forward_velocity(times, margins, sample_times, window=MOMENTUM_FORWARD_WINDOW):
    """Compute forward-looking velocity: Δmargin over next `window` seconds."""
    results = []
    
    for t in sample_times:
        idx_now = np.argmin(np.abs(times - t))
        idx_later = np.argmin(np.abs(times - (t + window)))
        
        actual_dt = times[idx_later] - times[idx_now]
        if actual_dt < window * 0.5:
            continue
        
        m_now = margins[idx_now]
        m_later = margins[idx_later]
        velocity = (m_later - m_now) / actual_dt
        
        results.append((t, m_now, velocity))
    
    return results


def process_momentum_game(game_id, home_team_id, away_team_id, pbp_data):
    """Process a single game for momentum analysis."""
    if len(pbp_data) < 10:
        return None
    
    pbp_data = sorted(pbp_data, key=lambda x: x[0])
    times = np.array([p[0] for p in pbp_data], dtype=float)
    margins = np.array([p[1] for p in pbp_data], dtype=float)
    
    game_end = times[-1] - MOMENTUM_FORWARD_WINDOW
    sample_times = np.arange(MOMENTUM_SAMPLE_INTERVAL, game_end, MOMENTUM_SAMPLE_INTERVAL)
    
    if len(sample_times) < 5:
        return None
    
    velocity_data = compute_forward_velocity(times, margins, sample_times)
    if not velocity_data:
        return None
    
    home_abbrev = TEAM_ID_TO_ABBREV.get(home_team_id, "???")
    away_abbrev = TEAM_ID_TO_ABBREV.get(away_team_id, "???")
    
    result = {
        home_abbrev: defaultdict(lambda: {'velocity': [], 'frequency': defaultdict(float)}),
        away_abbrev: defaultdict(lambda: {'velocity': [], 'frequency': defaultdict(float)})
    }
    
    for t, margin, velocity in velocity_data:
        modes = momentum_get_mode(t)
        
        m_home = int(round(margin))
        m_away = int(round(-margin))
        
        for mode in modes:
            result[home_abbrev][mode]['velocity'].append((margin, velocity))
            result[away_abbrev][mode]['velocity'].append((-margin, -velocity))
            
            if -25 <= m_home <= 25:
                result[home_abbrev][mode]['frequency'][m_home] += MOMENTUM_SAMPLE_INTERVAL
            if -25 <= m_away <= 25:
                result[away_abbrev][mode]['frequency'][m_away] += MOMENTUM_SAMPLE_INTERVAL
    
    return result


def aggregate_by_margin(data_points, min_samples=3):
    """Aggregate (margin, velocity) pairs into margin → avg_velocity."""
    bins = defaultdict(list)
    
    for margin, velocity in data_points:
        m_int = int(round(margin))
        if -25 <= m_int <= 25:
            bins[m_int].append(velocity)
    
    result = {}
    for m in MOMENTUM_MARGIN_RANGE:
        if m in bins and len(bins[m]) >= min_samples:
            arr = np.array(bins[m])
            result[m] = {
                'mean': float(np.mean(arr)),
                'std': float(np.std(arr)),
                'n': len(arr)
            }
        else:
            result[m] = {'mean': None, 'std': None, 'n': len(bins.get(m, []))}
    
    return result


def smooth_velocity_curve(margin_data, sigma=MOMENTUM_SMOOTH_SIGMA):
    """Smooth velocity curve across margin axis using Gaussian filter."""
    if not SCIPY_AVAILABLE:
        return margin_data
    
    values = []
    valid_mask = []
    
    for m in MOMENTUM_MARGIN_RANGE:
        d = margin_data.get(m, {})
        if d.get('mean') is not None:
            values.append(d['mean'])
            valid_mask.append(True)
        else:
            values.append(0)
            valid_mask.append(False)
    
    values = np.array(values)
    valid_mask = np.array(valid_mask)
    
    if np.sum(valid_mask) < 5:
        return margin_data
    
    valid_indices = np.where(valid_mask)[0]
    invalid_indices = np.where(~valid_mask)[0]
    
    if len(invalid_indices) > 0 and len(valid_indices) > 0:
        values[invalid_indices] = np.interp(
            invalid_indices, valid_indices, values[valid_indices]
        )
    
    smoothed = gaussian_filter1d(values, sigma=sigma)
    
    result = {}
    for i, m in enumerate(MOMENTUM_MARGIN_RANGE):
        orig = margin_data.get(m, {})
        if valid_mask[i]:
            result[m] = {
                'mean': float(smoothed[i]),
                'std': orig.get('std'),
                'n': orig.get('n', 0)
            }
        else:
            result[m] = {'mean': None, 'std': None, 'n': 0}
    
    return result


def compute_momentum_data(conn):
    """Compute all momentum data from database."""
    print("  Computing momentum data...")
    
    games = conn.execute("""
        SELECT game_id, home_team_id, away_team_id, game_date
        FROM games ORDER BY game_date
    """).fetchall()
    
    team_velocity = defaultdict(lambda: defaultdict(list))
    team_frequency = defaultdict(lambda: defaultdict(lambda: defaultdict(float)))
    league_velocity = defaultdict(list)
    league_frequency = defaultdict(lambda: defaultdict(float))
    
    for i, (game_id, home_id, away_id, game_date) in enumerate(games):
        if (i + 1) % 100 == 0:
            print(f"    Momentum: {i+1}/{len(games)} games...")
        
        pbp = conn.execute("""
            SELECT period, clock, score_home, score_away
            FROM pbp WHERE game_id = ? ORDER BY action_number
        """, (game_id,)).fetchall()
        
        if not pbp:
            continue
        
        pbp_data = []
        for period, clock, score_home, score_away in pbp:
            elapsed = to_elapsed(period, clock)
            margin = score_home - score_away
            pbp_data.append((elapsed, margin))
        
        result = process_momentum_game(game_id, home_id, away_id, pbp_data)
        if result is None:
            continue
        
        for team, modes_dict in result.items():
            for mode, data in modes_dict.items():
                team_velocity[team][mode].extend(data['velocity'])
                for m, t in data['frequency'].items():
                    team_frequency[team][mode][m] += t
                    league_frequency[mode][m] += t
                league_velocity[mode].extend(data['velocity'])
    
    print("    Aggregating and smoothing momentum results...")
    
    output = {
        'meta': {
            'forward_window': MOMENTUM_FORWARD_WINDOW,
            'sample_interval': MOMENTUM_SAMPLE_INTERVAL,
            'smooth_sigma': MOMENTUM_SMOOTH_SIGMA,
            'games': len(games),
            'modes': ['all_game', 'Q1', 'Q2', 'Q3', 'Q4', 'clutch'],
            'margin_range': [-25, 25],
            'velocity_unit': 'points/second',
            'frequency_unit': 'seconds',
            'method': 'forward_difference_smoothed'
        },
        'teams': {},
        'league': {}
    }
    
    for team in sorted(team_velocity.keys()):
        output['teams'][team] = {}
        for mode in ['all_game', 'Q1', 'Q2', 'Q3', 'Q4', 'clutch']:
            points = team_velocity[team][mode]
            raw = aggregate_by_margin(points)
            smoothed = smooth_velocity_curve(raw)
            
            freq = {}
            for m in MOMENTUM_MARGIN_RANGE:
                freq[m] = team_frequency[team][mode].get(m, 0)
            
            output['teams'][team][mode] = {
                'velocity': smoothed,
                'frequency': freq
            }
    
    for mode in ['all_game', 'Q1', 'Q2', 'Q3', 'Q4', 'clutch']:
        raw = aggregate_by_margin(league_velocity[mode])
        smoothed = smooth_velocity_curve(raw)
        
        freq = {}
        for m in MOMENTUM_MARGIN_RANGE:
            freq[m] = league_frequency[mode].get(m, 0)
        
        output['league'][mode] = {
            'velocity': smoothed,
            'frequency': freq
        }
    
    return output


# =============================================================================
# CLUTCH INDEX FUNCTIONS (from compute_clutch.py)
# =============================================================================

def compute_tension(margin, possession_team_id, home_team_id):
    """Compute tension at a moment."""
    gap = abs(margin)
    
    if margin > 0:
        trailing_has_ball = (possession_team_id != home_team_id) and (possession_team_id != 0)
    elif margin < 0:
        trailing_has_ball = (possession_team_id == home_team_id)
    else:
        trailing_has_ball = True
    
    possession_bonus = CLUTCH_ALPHA if trailing_has_ball else 0
    tension = (1 + possession_bonus) / (gap + CLUTCH_BETA)
    
    return tension


def count_lead_changes_clutch(margins):
    """Count lead changes in a sequence of margins."""
    prev_sign = 0
    lead_changes = 0
    
    for margin in margins:
        if margin > 0:
            sign = 1
        elif margin < 0:
            sign = -1
        else:
            continue
        
        if prev_sign != 0 and sign != prev_sign:
            lead_changes += 1
        prev_sign = sign
    
    return lead_changes


def compute_period_clutch_idx(state_at, start_elapsed, end_elapsed, duration, home_team_id):
    """Compute clutch index for a period (Q4 or OT)."""
    margins = []
    tension_sum = 0
    n_samples = 0
    
    for e in range(start_elapsed, end_elapsed + 1, 10):
        if e not in state_at:
            continue
        
        margin, poss = state_at[e]
        margins.append(margin)
        
        t_norm = (e - start_elapsed) / duration if duration > 0 else 0
        weight = t_norm ** 2
        
        tension = compute_tension(margin, poss, home_team_id)
        tension_sum += tension * weight
        n_samples += 1
    
    if n_samples == 0:
        return 0, 0
    
    raw_integral = tension_sum / n_samples
    lead_changes = count_lead_changes_clutch(margins)
    
    return raw_integral, lead_changes


def extract_margin_timeline(state_at, start_elapsed, end_elapsed, sample_interval=15):
    """Extract margin timeline for visualization."""
    timeline = []
    for e in range(start_elapsed, end_elapsed + 1, sample_interval):
        if e in state_at:
            margin, _ = state_at[e]
            timeline.append([e - start_elapsed, margin])
    return timeline


def compute_game_clutch_idx(game_id, home_team_id, away_team_id, pbp_data):
    """Compute clutch index for a single game."""
    if not pbp_data:
        return None
    
    state_at = {}
    final_score_home = 0
    final_score_away = 0
    
    for period, clock, score_home, score_away, poss in pbp_data:
        elapsed = to_elapsed(period, clock)
        margin = score_home - score_away
        
        if score_home > final_score_home:
            final_score_home = score_home
        if score_away > final_score_away:
            final_score_away = score_away
        
        if poss and poss != 0:
            state_at[elapsed] = (margin, poss)
        elif elapsed not in state_at:
            state_at[elapsed] = (margin, 0)
    
    sorted_elapsed = sorted(state_at.keys())
    if not sorted_elapsed:
        return None
    
    max_elapsed = int(max(sorted_elapsed))
    last_margin, last_poss = 0, 0
    
    for e in range(0, max_elapsed + 1):
        if e in state_at:
            m, p = state_at[e]
            last_margin = m
            if p != 0:
                last_poss = p
            state_at[e] = (last_margin, last_poss)
        else:
            state_at[e] = (last_margin, last_poss)
    
    Q4_START = 2160
    Q4_END = min(2880, max_elapsed)
    Q4_DURATION = 720
    
    if Q4_END < Q4_START:
        return None
    
    q4_raw, q4_lc = compute_period_clutch_idx(state_at, Q4_START, Q4_END, Q4_DURATION, home_team_id)
    q4_multiplier = 1 + CLUTCH_GAMMA * q4_lc
    q4_clutch = q4_multiplier * q4_raw
    
    q4_timeline = extract_margin_timeline(state_at, Q4_START, Q4_END)
    
    went_to_ot = max_elapsed > 2880
    ot_clutch_total = 0
    ot_lc_total = 0
    ot_count = 0
    ot_timelines = []
    
    if went_to_ot:
        ot_start = 2880
        while ot_start < max_elapsed:
            ot_end = min(ot_start + 300, max_elapsed)
            ot_duration = 300
            
            ot_raw, ot_lc = compute_period_clutch_idx(state_at, ot_start, ot_end, ot_duration, home_team_id)
            ot_multiplier = 1 + CLUTCH_GAMMA * ot_lc
            ot_clutch = ot_multiplier * ot_raw
            
            ot_clutch_total += 0.5 * ot_clutch
            ot_lc_total += ot_lc
            ot_count += 1
            
            ot_timeline = extract_margin_timeline(state_at, ot_start, ot_end)
            ot_timelines.append(ot_timeline)
            
            ot_start += 300
    
    total_clutch = q4_clutch + ot_clutch_total
    
    final_margin = state_at.get(max_elapsed, (0, 0))[0]
    home_won = final_margin > 0
    
    if final_score_home > final_score_away:
        winner = TEAM_ID_TO_ABBREV.get(home_team_id, "HOME")
    elif final_score_away > final_score_home:
        winner = TEAM_ID_TO_ABBREV.get(away_team_id, "AWAY")
    else:
        winner = "TIE"
    
    return {
        "clutch_index": round(total_clutch, 4),
        "q4_index": round(q4_clutch, 4),
        "q4_lead_changes": q4_lc,
        "ot_index": round(ot_clutch_total, 4),
        "ot_lead_changes": ot_lc_total,
        "ot_count": ot_count,
        "went_to_ot": went_to_ot,
        "home_won": home_won,
        "final_margin": final_margin,
        "score_home": final_score_home,
        "score_away": final_score_away,
        "winner": winner,
        "q4_timeline": q4_timeline,
        "ot_timelines": ot_timelines
    }


def compute_clutch_index_data(conn):
    """Compute all clutch index data from database."""
    print("  Computing clutch index data...")
    
    # Check if possession column exists
    cursor = conn.execute("PRAGMA table_info(pbp)")
    columns = [row[1] for row in cursor.fetchall()]
    has_possession = 'possession' in columns
    
    if not has_possession:
        print("    WARNING: pbp table missing 'possession' column. Using 0 for all.")
    
    games = conn.execute("SELECT game_id, home_team_id, away_team_id, game_date FROM games").fetchall()
    
    game_results = {}
    team_stats = defaultdict(lambda: {
        "games": 0,
        "clutch_sum": 0,
        "wins": 0,
        "losses": 0,
        "ot_games": 0,
        "high_clutch_games": 0,
        "low_clutch_games": 0,
    })
    
    for i, (game_id, home_id, away_id, game_date) in enumerate(games):
        if (i + 1) % 100 == 0:
            print(f"    Clutch index: {i+1}/{len(games)} games...")
        
        if has_possession:
            cursor = conn.execute("""
                SELECT period, clock, score_home, score_away, possession
                FROM pbp
                WHERE game_id = ?
                ORDER BY action_number
            """, (game_id,))
        else:
            cursor = conn.execute("""
                SELECT period, clock, score_home, score_away, 0 as possession
                FROM pbp
                WHERE game_id = ?
                ORDER BY action_number
            """, (game_id,))
        
        pbp_data = cursor.fetchall()
        
        result = compute_game_clutch_idx(game_id, home_id, away_id, pbp_data)
        
        if result is None:
            continue
        
        home_abbrev = TEAM_ID_TO_ABBREV.get(home_id, "???")
        away_abbrev = TEAM_ID_TO_ABBREV.get(away_id, "???")
        
        game_results[game_id] = {
            "home": home_abbrev,
            "away": away_abbrev,
            "date": game_date,
            **result
        }
        
        clutch_idx = result["clutch_index"]
        went_to_ot = result["went_to_ot"]
        home_won = result["home_won"]
        
        # Aggregate for home team
        team_stats[home_abbrev]["games"] += 1
        team_stats[home_abbrev]["clutch_sum"] += clutch_idx
        if home_won:
            team_stats[home_abbrev]["wins"] += 1
        else:
            team_stats[home_abbrev]["losses"] += 1
        if went_to_ot:
            team_stats[home_abbrev]["ot_games"] += 1
        if clutch_idx > 0.2:
            team_stats[home_abbrev]["high_clutch_games"] += 1
        if clutch_idx < 0.05:
            team_stats[home_abbrev]["low_clutch_games"] += 1
        
        # Aggregate for away team
        team_stats[away_abbrev]["games"] += 1
        team_stats[away_abbrev]["clutch_sum"] += clutch_idx
        if not home_won:
            team_stats[away_abbrev]["wins"] += 1
        else:
            team_stats[away_abbrev]["losses"] += 1
        if went_to_ot:
            team_stats[away_abbrev]["ot_games"] += 1
        if clutch_idx > 0.2:
            team_stats[away_abbrev]["high_clutch_games"] += 1
        if clutch_idx < 0.05:
            team_stats[away_abbrev]["low_clutch_games"] += 1
    
    # Compute team averages
    team_summary = {}
    for team, stats in team_stats.items():
        if stats["games"] == 0:
            continue
        team_summary[team] = {
            "games": stats["games"],
            "avg_clutch": round(stats["clutch_sum"] / stats["games"], 4),
            "wins": stats["wins"],
            "losses": stats["losses"],
            "ot_games": stats["ot_games"],
            "high_clutch_pct": round(stats["high_clutch_games"] / stats["games"] * 100, 1),
            "low_clutch_pct": round(stats["low_clutch_games"] / stats["games"] * 100, 1),
        }
    
    # Sort games by clutch index
    sorted_games = sorted(game_results.items(), key=lambda x: x[1]["clutch_index"], reverse=True)
    
    return {
        "meta": {
            "parameters": {"alpha": CLUTCH_ALPHA, "beta": CLUTCH_BETA, "gamma": CLUTCH_GAMMA}
        },
        "team_summary": team_summary,
        "games": game_results,
        "top_10": [{"game_id": gid, **data} for gid, data in sorted_games[:10]],
        "bottom_10": [{"game_id": gid, **data} for gid, data in sorted_games[-10:]],
    }


# =============================================================================
# WIN PROBABILITY SWINGS (from espn_wp.db)
# =============================================================================
#
# This section analyzes ESPN win probability data to find the biggest
# momentum-shifting plays of the season. Only actual basketball plays
# (makes, blocks) are considered - not administrative events.
#
# Requires: espn_wp.db with nba_game_id mapping (from fetch_data.py --link-ids)
# =============================================================================

ESPN_DB_PATH = "espn_wp.db"


def compute_wp_swings(top_n=100):
    """
    Compute biggest WP swings from actual basketball plays.
    
    Only includes scoring plays (makes) and blocks. Excludes:
    - End of quarter/period
    - Timeouts
    - Substitutions
    - Rebounds
    - Fouls
    - Turnovers (unless resulting from block)
    
    Algorithm:
        1. For each game, compute WP delta between consecutive plays
           using LAG() window function
        2. Filter to plays where play_text contains ' makes ' or ' block '
        3. Sort by absolute WP delta descending
        4. Return top N swings with full game context
    
    Args:
        top_n: Number of top swings to return (default 100)
    
    Returns:
        dict with:
            meta: Configuration info
            swings: List of top N plays by WP swing, each containing:
                - wp_delta: Change in home team win probability (-1 to +1)
                - abs_delta: Absolute value of wp_delta
                - play_text: Full play description (e.g., "LeBron James makes 23-foot three point jumper")
                - player_name: Player who made the play
                - time_display: Human-readable time (e.g., "Q4 48:00")
                - matchup: Away@Home format
                - benefited_team: Team abbreviation that gained WP
                - nba_game_id: Links to nba_pbp.db
                - All other game context fields
            player_leaderboard: Top 30 players by weighted WP swing, with:
                - clutch_plays: Count of plays in top N
                - weighted_score: Sum of deltas with decay (1st×1, 2nd×0.75, 3rd×0.5625...)
                - total_swing: Sum of absolute WP deltas (no decay)
                - avg_swing: Average absolute WP delta
                - max_swing: Biggest single play
                - top_plays: Up to 3 example plays
            
            Weighted scoring uses decay factor 0.75 per subsequent play.
            This rewards peak performance over volume - a player with one 
            massive 0.9 swing ranks above someone with three 0.3 swings.
    """
    print("  Computing WP swings...")
    
    conn = sqlite3.connect(ESPN_DB_PATH)
    
    # Load player lookup from nba_pbp.db for headshots
    player_id_lookup = {}
    
    # Hardcoded overrides for players with name collisions (first_initial + last_name)
    # Format: "Full Name" -> player_id
    PLAYER_OVERRIDES = {
        "Amen Thompson": 1641765,
        "Ausar Thompson": 1641764,
        "Jalen Williams": 1631114,
        "Jaylin Williams": 1631126,
        "Andrew Wiggins": 203952,
        "Aaron Wiggins": 1630598,
    }
    
    import unicodedata
    def normalize_name(name):
        """Strip diacritics: Vučević -> Vucevic, Dončić -> Doncic"""
        if not name:
            return ""
        # Decompose unicode, remove combining marks, recompose
        nfkd = unicodedata.normalize('NFKD', name)
        ascii_name = ''.join(c for c in nfkd if not unicodedata.combining(c))
        return ascii_name.lower()
    
    try:
        nba_conn = sqlite3.connect(NBA_DB_PATH)
        players = nba_conn.execute("SELECT person_id, name FROM players").fetchall()
        for pid, name in players:
            if not name:
                continue
            # Store by "first_initial + last_name" pattern
            # e.g., "N. Vučević" -> key "n_vucevic" (normalized)
            parts = name.split()
            if len(parts) >= 2:
                first_part = parts[0].rstrip('.').lower()
                last_name = normalize_name(parts[-1])
                first_initial = first_part[0] if first_part else ""
                key = f"{first_initial}_{last_name}"
                player_id_lookup[key] = pid
        nba_conn.close()
        print(f"    Loaded {len(players)} players for headshot lookup")
    except Exception as e:
        print(f"    Warning: Could not load players for headshots: {e}")
    
    def get_player_id(full_name):
        """Match full name (e.g., 'Nikola Vucevic') to player_id using first initial + last name."""
        if not full_name:
            return None
        # Check overrides first
        if full_name in PLAYER_OVERRIDES:
            return PLAYER_OVERRIDES[full_name]
        parts = full_name.split()
        if len(parts) >= 2:
            first_initial = parts[0][0].lower()
            last_name = normalize_name(parts[-1])
            key = f"{first_initial}_{last_name}"
            return player_id_lookup.get(key)
        return None
    
    # Get swings with game context
    swings = conn.execute("""
        WITH play_deltas AS (
            SELECT 
                w.espn_game_id,
                w.play_id,
                w.play_text,
                w.play_type,
                w.player_name,
                w.elapsed,
                w.period,
                w.home_score,
                w.away_score,
                w.home_wp,
                w.home_wp - LAG(w.home_wp) OVER (
                    PARTITION BY w.espn_game_id ORDER BY w.sequence
                ) as wp_delta
            FROM wp_plays w
            WHERE w.home_wp IS NOT NULL
        )
        SELECT 
            d.espn_game_id,
            d.play_id,
            d.play_text,
            d.play_type,
            d.player_name,
            d.elapsed,
            d.period,
            d.home_score,
            d.away_score,
            d.home_wp,
            d.wp_delta,
            g.nba_game_id,
            g.date,
            g.home_abbrev,
            g.away_abbrev,
            g.home_nba_team_id,
            g.away_nba_team_id,
            g.home_score as final_home,
            g.away_score as final_away
        FROM play_deltas d
        JOIN espn_games g ON d.espn_game_id = g.espn_game_id
        WHERE (d.play_text LIKE '% makes %' OR d.play_text LIKE '% block %')
          AND d.period >= 4
          AND d.wp_delta IS NOT NULL
        ORDER BY ABS(d.wp_delta) DESC
        LIMIT ?
    """, (top_n * 2,)).fetchall()  # Fetch extra, filter later
    
    conn.close()
    
    # Blocklist for corrupt ESPN entries (date, player_substring, play_substring)
    # These have data corruption (e.g., LAG() grabbed wrong row from mid-game)
    BLOCKLIST = [
        ("20251025", "Drummond", "free throw 2 of 2"),  # CHA@PHI - ESPN sequence gap
    ]
    
    results = []
    for row in swings:
        (espn_game_id, play_id, play_text, play_type, player_name,
         elapsed, period, home_score, away_score, home_wp, wp_delta,
         nba_game_id, date, home_abbrev, away_abbrev, 
         home_nba_team_id, away_nba_team_id, final_home, final_away) = row
        
        if wp_delta is None:
            continue
        
        # Skip blocklisted corrupt entries
        blocked = False
        for block_date, block_player, block_play in BLOCKLIST:
            if (date == block_date and 
                block_player in (player_name or "") and 
                block_play in (play_text or "")):
                blocked = True
                break
        if blocked:
            continue
        
        # Convert ESPN abbrevs to NBA abbrevs
        home_nba = ESPN_TO_NBA.get(home_abbrev, home_abbrev)
        away_nba = ESPN_TO_NBA.get(away_abbrev, away_abbrev)
        
        # Format date from YYYYMMDD to YYYY-MM-DD
        if date and len(date) == 8:
            date_formatted = f"{date[:4]}-{date[4:6]}-{date[6:]}"
        else:
            date_formatted = date
        
        # Determine which team benefited
        if wp_delta > 0:
            benefited_team = home_nba
            hurt_team = away_nba
        else:
            benefited_team = away_nba
            hurt_team = home_nba
        
        # Format time
        minutes = elapsed // 60
        seconds = elapsed % 60
        
        results.append({
            "rank": len(results) + 1,
            "wp_delta": round(wp_delta, 3),
            "abs_delta": round(abs(wp_delta), 3),
            "home_wp_after": round(home_wp, 3),
            "play_text": play_text[:150] if play_text else "",
            "play_type": play_type,
            "player_name": player_name,
            "player_id": get_player_id(player_name),
            "period": period,
            "elapsed": elapsed,
            "time_display": f"Q{period} {minutes}:{seconds:02d}",
            "score_at_play": f"{away_score}-{home_score}",
            "espn_game_id": espn_game_id,
            "nba_game_id": nba_game_id,
            "date": date_formatted,
            "home_team": home_nba,
            "away_team": away_nba,
            "home_nba_team_id": home_nba_team_id,
            "away_nba_team_id": away_nba_team_id,
            "final_score": f"{final_away}-{final_home}",
            "matchup": f"{away_nba}@{home_nba}",
            "benefited_team": benefited_team,
        })
        
        if len(results) >= top_n:
            break
    
    # Re-rank after filtering
    for i, r in enumerate(results):
        r["rank"] = i + 1
    
    # Aggregate by player
    player_swings = defaultdict(lambda: {"count": 0, "deltas": [], "plays": []})
    for r in results:
        p = r["player_name"]
        if p:
            player_swings[p]["count"] += 1
            player_swings[p]["deltas"].append(r["abs_delta"])
            if len(player_swings[p]["plays"]) < 3:
                player_swings[p]["plays"].append({
                    "delta": r["wp_delta"],
                    "text": r["play_text"][:60],
                    "matchup": r["matchup"],
                    "date": r["date"]
                })
    
    # Top clutch players with decaying weights
    # 1st play: weight=1, 2nd: 0.75, 3rd: 0.75^2, etc.
    DECAY = 0.75
    player_leaderboard = []
    for player, data in player_swings.items():
        # Sort deltas descending (biggest first)
        sorted_deltas = sorted(data["deltas"], reverse=True)
        
        # Apply decaying weights
        weighted_sum = 0
        for i, delta in enumerate(sorted_deltas):
            weight = DECAY ** i
            weighted_sum += delta * weight
        
        total_abs = sum(data["deltas"])
        
        player_leaderboard.append({
            "player": player,
            "clutch_plays": data["count"],
            "weighted_score": round(weighted_sum, 3),
            "total_swing": round(total_abs, 3),
            "avg_swing": round(total_abs / data["count"], 3),
            "max_swing": round(sorted_deltas[0], 3),
            "top_plays": data["plays"]
        })
    
    player_leaderboard.sort(key=lambda x: x["weighted_score"], reverse=True)
    
    return {
        "meta": {
            "top_n": top_n,
            "filter": "Q4+ only, makes and blocks",
            "source": "espn_wp.db"
        },
        "swings": results,
        "player_leaderboard": player_leaderboard[:30]
    }


# =============================================================================
# GAME EXCITEMENT INDEX (Entropy Integral)
# =============================================================================
#
# Computes ∫ H(wp(t)) dt for each game, where H is Shannon entropy.
# 
# H(p) = -p*log2(p) - (1-p)*log2(1-p)
#
# - Maximum at wp=0.5 (H=1 bit): game is perfectly uncertain
# - Minimum at wp=0 or 1 (H=0): game is decided
#
# The integral (in bit-minutes) measures total "suspense" over the game.
# High values = tight games that stayed close
# Low values = blowouts decided early
#
# =============================================================================

def compute_game_excitement():
    """
    Compute excitement index for all games using entropy integral.
    
    Returns:
        dict with:
            meta: Description and methodology
            games: List of games ranked by excitement, each with:
                - espn_game_id, nba_game_id
                - date, matchup, final_score
                - excitement_raw: ∫H(wp)dt in bit-minutes
                - excitement_norm: Normalized by game length (0-1 scale)
                - avg_entropy: Mean entropy (bits)
                - time_close: Minutes spent with |wp - 0.5| < 0.1
                - lead_changes: Number of times wp crossed 0.5
                - max_entropy_time: When game was most uncertain
    """
    import math
    
    print("  Computing game excitement (entropy integral)...")
    
    conn = sqlite3.connect(ESPN_DB_PATH)
    
    def entropy(p):
        """Shannon entropy for binary outcome. Returns bits."""
        if p <= 0 or p >= 1:
            return 0.0
        return -p * math.log2(p) - (1 - p) * math.log2(1 - p)
    
    # Get all games with WP data
    games = conn.execute("""
        SELECT DISTINCT 
            g.espn_game_id,
            g.nba_game_id,
            g.date,
            g.home_abbrev,
            g.away_abbrev,
            g.home_score,
            g.away_score
        FROM espn_games g
        JOIN wp_plays w ON g.espn_game_id = w.espn_game_id
        WHERE g.home_score IS NOT NULL
        ORDER BY g.date DESC
    """).fetchall()
    
    print(f"    Found {len(games)} games with WP data")
    
    results = []
    
    for espn_game_id, nba_game_id, date, home, away, home_score, away_score in games:
        # Get WP timeline for this game
        wp_data = conn.execute("""
            SELECT elapsed, home_wp
            FROM wp_plays
            WHERE espn_game_id = ?
              AND home_wp IS NOT NULL
              AND elapsed IS NOT NULL
            ORDER BY elapsed
        """, (espn_game_id,)).fetchall()
        
        if len(wp_data) < 2:
            continue
        
        # Compute entropy integral using trapezoidal rule
        total_entropy = 0.0
        time_close = 0.0  # Time with wp in [0.4, 0.6]
        lead_changes = 0
        prev_leader = None  # None, 'home', 'away'
        max_entropy = 0.0
        max_entropy_elapsed = 0
        
        for i in range(1, len(wp_data)):
            t0, wp0 = wp_data[i-1]
            t1, wp1 = wp_data[i]
            
            if t0 is None or t1 is None or wp0 is None or wp1 is None:
                continue
            
            dt = (t1 - t0) / 60.0  # Convert to minutes
            if dt <= 0:
                continue
            
            h0 = entropy(wp0)
            h1 = entropy(wp1)
            
            # Trapezoidal integration
            total_entropy += 0.5 * (h0 + h1) * dt
            
            # Track time spent close (wp in [0.4, 0.6])
            if 0.4 <= wp0 <= 0.6 or 0.4 <= wp1 <= 0.6:
                time_close += dt
            
            # Track lead changes with hysteresis (must cross 0.5 by 2% margin)
            # Only update leader when WP goes definitively past threshold
            if wp1 > 0.52 and prev_leader != 'home':
                if prev_leader == 'away':
                    lead_changes += 1
                prev_leader = 'home'
            elif wp1 < 0.48 and prev_leader != 'away':
                if prev_leader == 'home':
                    lead_changes += 1
                prev_leader = 'away'
            
            # Track max entropy moment
            if h1 > max_entropy:
                max_entropy = h1
                max_entropy_elapsed = t1
        
        # Game length in minutes
        game_length = wp_data[-1][0] / 60.0 if wp_data[-1][0] else 48.0
        if game_length < 1:
            game_length = 48.0
        
        # Normalized excitement (0-1 scale, 1 = max possible = always at wp=0.5)
        excitement_norm = total_entropy / game_length if game_length > 0 else 0
        
        # Average entropy
        entropies = [entropy(wp) for _, wp in wp_data if wp is not None]
        avg_entropy = sum(entropies) / len(entropies) if entropies else 0
        
        # Format date
        date_fmt = f"{date[:4]}-{date[4:6]}-{date[6:]}" if date and len(date) == 8 else date
        
        # Format max entropy time
        max_mins = int(max_entropy_elapsed // 60)
        max_secs = int(max_entropy_elapsed % 60)
        period = min(4, max_mins // 12 + 1)
        period_mins = max_mins % 12
        max_time_display = f"Q{period} {period_mins}:{max_secs:02d}"
        
        # Convert ESPN abbreviations to NBA
        home_nba = ESPN_TO_NBA.get(home, home)
        away_nba = ESPN_TO_NBA.get(away, away)
        
        # Sample WP timeline (~1 point per minute, max 70 points for OT games)
        # First sort by elapsed time to ensure monotonic order
        wp_data_sorted = sorted([(t, wp) for t, wp in wp_data if t is not None and wp is not None], key=lambda x: x[0])
        
        wp_timeline = []
        sample_interval = max(1, len(wp_data_sorted) // 70)
        for i in range(0, len(wp_data_sorted), sample_interval):
            t, wp = wp_data_sorted[i]
            wp_timeline.append([round(t / 60, 1), round(wp, 3)])
        # Always include last point
        if wp_data_sorted:
            last_t, last_wp = wp_data_sorted[-1]
            if not wp_timeline or wp_timeline[-1][0] != round(last_t / 60, 1):
                wp_timeline.append([round(last_t / 60, 1), round(last_wp, 3)])
        
        results.append({
            "espn_game_id": espn_game_id,
            "nba_game_id": nba_game_id,
            "date": date_fmt,
            "matchup": f"{away_nba}@{home_nba}",
            "final_score": f"{away_score}-{home_score}",
            "excitement_raw": round(total_entropy, 2),  # bit-minutes
            "excitement_norm": round(excitement_norm, 3),  # 0-1 scale
            "avg_entropy": round(avg_entropy, 3),  # bits
            "time_close": round(time_close, 1),  # minutes with wp near 0.5
            "lead_changes": lead_changes,
            "game_length": round(game_length, 1),
            "max_entropy_time": max_time_display,
            "home_team": home_nba,
            "away_team": away_nba,
            "wp_timeline": wp_timeline,
        })
    
    # Sort by excitement (raw bit-minutes)
    results.sort(key=lambda x: x["excitement_raw"], reverse=True)
    
    # Add ranks
    for i, r in enumerate(results):
        r["rank"] = i + 1
    
    conn.close()
    
    print(f"    Computed excitement for {len(results)} games")
    print(f"    Most exciting: {results[0]['matchup']} ({results[0]['date']}) - {results[0]['excitement_raw']} bit-min")
    print(f"    Least exciting: {results[-1]['matchup']} ({results[-1]['date']}) - {results[-1]['excitement_raw']} bit-min")
    
    return {
        "meta": {
            "description": "Game excitement measured by integral of Shannon entropy over time",
            "formula": "∫ H(wp(t)) dt where H(p) = -p*log2(p) - (1-p)*log2(1-p)",
            "units": "bit-minutes (excitement_raw) or normalized 0-1 (excitement_norm)",
            "interpretation": "High = tight game, Low = blowout",
            "source": "espn_wp.db"
        },
        "games": results
    }


# =============================================================================
# YOUTUBE INTEGRATION FOR WP SWINGS
# =============================================================================
#
# Searches YouTube for video clips of top WP swings.
# Requires: google-api-python-client (pip install google-api-python-client)
# API Key: Set below or via YOUTUBE_API_KEY environment variable
#
# Cost: 100 units per search, 10,000 units/day free tier
#
# !!! REMOVE API KEY BEFORE MAKING CODE PUBLIC !!!
# =============================================================================

YOUTUBE_API_KEY = "youtube"  # REMOVE BEFORE PUBLISHING

TEAM_NAMES_FULL = {
    "ATL": "Hawks", "BOS": "Celtics", "BKN": "Nets", "CHA": "Hornets",
    "CHI": "Bulls", "CLE": "Cavaliers", "DAL": "Mavericks", "DEN": "Nuggets",
    "DET": "Pistons", "GSW": "Warriors", "HOU": "Rockets", "IND": "Pacers",
    "LAC": "Clippers", "LAL": "Lakers", "MEM": "Grizzlies", "MIA": "Heat",
    "MIL": "Bucks", "MIN": "Timberwolves", "NOP": "Pelicans", "NYK": "Knicks",
    "OKC": "Thunder", "ORL": "Magic", "PHI": "76ers", "PHX": "Suns",
    "POR": "Trail Blazers", "SAC": "Kings", "SAS": "Spurs", "TOR": "Raptors",
    "UTA": "Jazz", "WAS": "Wizards"
}

MONTHS = ["", "January", "February", "March", "April", "May", "June",
          "July", "August", "September", "October", "November", "December"]

TRUSTED_CHANNELS = ["NBA", "Chaz NBA", "Bleacher Report", "House of Highlights", "ESPN", "ClutchPoints"]


def youtube_build_query(swing):
    """Build YouTube search query for a swing.
    
    Format: "{player} game winner {home_team} {away_team} {month} {year}"
    
    This format distinguishes between multiple clutch plays by the same player
    (e.g., Vucevic has 2 buzzer beaters in different games against different teams).
    """
    away, home = swing['matchup'].split('@')
    home_name = TEAM_NAMES_FULL.get(home, home)
    away_name = TEAM_NAMES_FULL.get(away, away)
    player = swing.get('player_name') or ""
    
    # Extract month and year from date
    date = swing.get('date', '')
    month = ""
    year = ""
    if date and len(date) >= 10:
        month = MONTHS[int(date[5:7])]
        year = date[:4]
    
    # Build query with BOTH team names to disambiguate
    # e.g., "Nikola Vucevic game winner Bulls Pistons December 2025"
    query = f"{player} game winner {home_name} {away_name} {month} {year}"
    
    return query


def youtube_score_result(item, swing):
    """Score a YouTube search result for relevance.
    
    Priority order:
    1. Player name in title (most important - distinguishes specific plays)
    2. Channel trust: NBA, Chaz NBA > Bleacher Report > others
    3. Keywords: game winner, buzzer beater
    4. Penalize: full game highlights, extended highlights
    5. SEVERE penalty: wrong team name in title (different game!)
    """
    title = item["snippet"]["title"].lower()
    channel = item["snippet"]["channelTitle"]
    player = (swing.get("player_name") or "").lower()
    
    # Get the two teams in this game
    away, home = swing['matchup'].split('@')
    home_name = TEAM_NAMES_FULL.get(home, home).lower()
    away_name = TEAM_NAMES_FULL.get(away, away).lower()
    valid_teams = {home.lower(), away.lower(), home_name, away_name}
    
    score = 0
    
    # SEVERE PENALTY: Check if title mentions a DIFFERENT team (wrong game!)
    all_team_names = {v.lower() for v in TEAM_NAMES_FULL.values()}
    all_team_abbrevs = {k.lower() for k in TEAM_NAMES_FULL.keys()}
    all_teams = all_team_names | all_team_abbrevs
    
    for team in all_teams:
        if team in title and team not in valid_teams:
            # Title mentions a team NOT in this game - wrong video!
            score -= 500
            break
    
    # TOP PRIORITY: Player name in title (critical for disambiguation)
    if player and player in title:
        score += 100
    
    # Channel scoring (tiered)
    if channel == "NBA" or channel == "Chaz NBA":
        score += 50
    elif channel == "Bleacher Report":
        score += 40
    elif channel in ["House of Highlights", "ESPN", "ClutchPoints"]:
        score += 30
    
    # Content keywords
    if "game winner" in title or "game-winning" in title:
        score += 20
    if "buzzer" in title:
        score += 15
    if "clutch" in title:
        score += 10
    
    # PENALIZE full games and extended highlights (we want short clips)
    if "full game" in title or "extended" in title or "highlights" in title:
        score -= 50
    
    return score


def youtube_search_swing(youtube, swing):
    """
    Search YouTube for a single swing.
    
    Args:
        youtube: YouTube API client (from googleapiclient.discovery.build)
        swing: Swing dict from compute_wp_swings
    
    Returns:
        dict with youtube_id, youtube_url, youtube_title, youtube_channel, query
        or None if no results
    """
    query = youtube_build_query(swing)
    
    try:
        response = youtube.search().list(
            q=query,
            part="snippet",
            type="video",
            maxResults=5
        ).execute()
        
        items = response.get("items", [])
        
        if not items:
            return {"query": query, "youtube_id": None, "youtube_url": None,
                    "youtube_title": None, "youtube_channel": None}
        
        # Score and pick best
        scored = [(youtube_score_result(item, swing), item) for item in items]
        scored.sort(key=lambda x: -x[0])
        best_score, best = scored[0]
        
        video_id = best["id"]["videoId"]
        
        return {
            "query": query,
            "youtube_id": video_id,
            "youtube_url": f"https://www.youtube.com/watch?v={video_id}",
            "youtube_title": best["snippet"]["title"],
            "youtube_channel": best["snippet"]["channelTitle"],
            "search_score": best_score
        }
        
    except Exception as e:
        print(f"    YouTube API error: {e}")
        return {"query": query, "youtube_id": None, "youtube_url": None,
                "youtube_title": None, "youtube_channel": None, "error": str(e)}


def compute_wp_swings_youtube(swings, existing_youtube=None, api_key=None, top_n=30):
    """
    Search YouTube for WP swing clips, incrementally updating existing data.
    
    Args:
        swings: List of swings from compute_wp_swings()["swings"]
        existing_youtube: Existing _wp_swings_youtube data (to avoid re-searching)
        api_key: YouTube API key (or set YOUTUBE_API_KEY env var)
        top_n: Number of top swings to include (default 30)
    
    Returns:
        dict with meta and plays list, ready for unified["_wp_swings_youtube"]
    """
    import os
    import time
    
    # Get API key (priority: param > global > env var)
    key = api_key or YOUTUBE_API_KEY or os.environ.get("YOUTUBE_API_KEY")
    if not key:
        print("  WARNING: No YouTube API key. Skipping YouTube search.")
        print("  Set YOUTUBE_API_KEY in code or as env var.")
        return None
    
    # Try to import YouTube client
    try:
        from googleapiclient.discovery import build
        youtube = build('youtube', 'v3', developerKey=key)
    except ImportError:
        print("  WARNING: google-api-python-client not installed. Skipping YouTube.")
        print("  Run: pip install google-api-python-client")
        return None
    except Exception as e:
        print(f"  WARNING: YouTube API error: {e}")
        return None
    
    # Build lookup of existing YouTube data by unique key
    existing_lookup = {}
    if existing_youtube and "plays" in existing_youtube:
        for play in existing_youtube["plays"]:
            # Key by espn_game_id + player + period + elapsed
            key = f"{play.get('espn_game_id')}_{play.get('player')}_{play.get('period')}_{play.get('time_display')}"
            existing_lookup[key] = play
    
    print(f"  Existing YouTube entries: {len(existing_lookup)}")
    
    results = []
    new_searches = 0
    
    for swing in swings[:top_n]:
        # Extract player name (up until "makes" or "blocks")
        play_text = swing.get("play_text", "")
        if " makes " in play_text:
            player_action = play_text.split(" makes ")[0]
        elif " blocks " in play_text:
            player_action = play_text.split(" blocks ")[0]
        else:
            player_action = swing.get("player_name", "")
        
        # Calculate before WP
        wp_after = swing.get("home_wp_after", 0)
        wp_delta = swing.get("wp_delta", 0)
        wp_before = round(wp_after - wp_delta, 3)
        
        # Format matchup as "AWAY vs HOME"
        away, home = swing["matchup"].split("@")
        matchup_display = f"{away} vs {home}"
        
        # Check if we already have YouTube data for this play
        lookup_key = f"{swing.get('espn_game_id')}_{player_action}_{swing.get('period')}_{swing.get('time_display')}"
        
        if lookup_key in existing_lookup:
            # Use existing data
            existing = existing_lookup[lookup_key]
            yt_data = {
                "youtube_id": existing.get("youtube_id"),
                "youtube_url": existing.get("youtube_url"),
                "youtube_title": existing.get("youtube_title"),
                "youtube_channel": existing.get("youtube_channel"),
            }
            print(f"  [{swing['rank']:2d}] {player_action[:20]:<20} (cached)")
        else:
            # Search YouTube
            print(f"  [{swing['rank']:2d}] {player_action[:20]:<20} searching...", end=" ")
            yt_data = youtube_search_swing(youtube, swing)
            new_searches += 1
            
            if yt_data.get("youtube_id"):
                print(f"✓ {yt_data['youtube_title'][:40]}")
            else:
                print("✗ no results")
            
            time.sleep(0.5)  # Rate limit
        
        results.append({
            "rank": swing["rank"],
            "wp_delta": wp_delta,
            "wp_before": wp_before,
            "wp_after": wp_after,
            "date": swing["date"],
            "matchup": matchup_display,
            "home_team": home,
            "away_team": away,
            "play_text": play_text,
            "player": player_action,
            "player_id": swing.get("player_id"),
            "period": swing["period"],
            "time_display": swing["time_display"],
            "score_at_play": swing["score_at_play"],
            "final_score": swing["final_score"],
            "benefited_team": swing["benefited_team"],
            "youtube_id": yt_data.get("youtube_id"),
            "youtube_url": yt_data.get("youtube_url"),
            "youtube_title": yt_data.get("youtube_title"),
            "youtube_channel": yt_data.get("youtube_channel"),
            "espn_game_id": swing.get("espn_game_id"),
            "nba_game_id": swing.get("nba_game_id"),
        })
    
    print(f"  New YouTube searches: {new_searches} (cost: {new_searches * 100} units)")
    
    return {
        "meta": {
            "description": "Top WP swings with YouTube video links",
            "count": len(results),
            "source": "ESPN win probability + YouTube API search"
        },
        "plays": results
    }


# =============================================================================
# MAIN
# =============================================================================

def main():
    print("=" * 70)
    print("COMPUTE UNIFIED DATA")
    print("=" * 70)
    print(f"Time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print()
    
    # -------------------------------------------------------------------------
    # PART 1: DISPLAY DATA (from raw_state.json)
    # -------------------------------------------------------------------------
    print("PART 1: DISPLAY DATA")
    print("-" * 40)
    
    print(f"Loading {RAW_STATE_PATH}...")
    try:
        with open(RAW_STATE_PATH, "r") as f:
            raw_state = json.load(f)
    except FileNotFoundError:
        print(f"ERROR: {RAW_STATE_PATH} not found. Run update_raw.py first.")
        return
    
    print(f"Raw state last updated: {raw_state['meta']['last_updated']}")
    
    player_names = raw_state.get("player_names", {})
    print(f"Loaded {len(player_names)} player names")
    
    # Load player GP from player_stats.db
    player_gp = {}
    try:
        conn_stats = sqlite3.connect("player_stats.db")
        cursor = conn_stats.execute("SELECT PLAYER_ID, GP FROM player_season_stats")
        for row in cursor:
            player_gp[str(int(row[0]))] = int(row[1])
        conn_stats.close()
        print(f"Loaded {len(player_gp)} player GP values")
    except Exception as e:
        print(f"Warning: Could not load player GP: {e}")
    
    print("\nComputing display data...")
    display_data = {}
    
    for team_abbrev in TEAM_COLORS.keys():
        print(f"  {team_abbrev}...", end=" ", flush=True)
        
        team_raw = raw_state["teams"].get(team_abbrev)
        if team_raw:
            display_data[team_abbrev] = compute_team_display(team_abbrev, team_raw, player_names, player_gp)
            print("done")
        else:
            print("no data")
    
    # Compute league-wide win probability
    print("\nComputing league win probability...")
    league_win_prob = {}
    for team_abbrev, team_display in display_data.items():
        for key, value in team_display.get("win_prob", {}).items():
            if key not in league_win_prob:
                league_win_prob[key] = {"total_pct": 0, "total_games": 0}
            league_win_prob[key]["total_pct"] += value[0] * value[1]
            league_win_prob[key]["total_games"] += value[1]
    
    league_win_prob_final = {}
    for key, data in league_win_prob.items():
        if data["total_games"] > 0:
            avg_pct = data["total_pct"] / data["total_games"]
            league_win_prob_final[key] = [round(avg_pct, 1), data["total_games"]]
    
    display_data["_league"] = {"win_prob": league_win_prob_final}
    
    # Compute game shape clusters
    print("\nComputing game shape clusters...")
    clusters = compute_game_clusters(raw_state, k=5)
    if clusters:
        display_data["_clusters"] = clusters
        print(f"  Clustered {len(clusters['games'])} games into {clusters['k']} clusters")
    else:
        print("  No game shapes data found")
    
    # Compute timeout efficiency rankings
    print("\nComputing timeout rankings...")
    timeout_rankings = compute_timeout_rankings(display_data)
    if timeout_rankings:
        display_data["_timeout_rankings"] = timeout_rankings
        print(f"  Computed rankings for {len(timeout_rankings['my_to'])} teams")
    else:
        print("  No timeout data found")
    
    # -------------------------------------------------------------------------
    # PART 2: MOMENTUM DATA (from nba_pbp.db)
    # -------------------------------------------------------------------------
    print()
    print("PART 2: MOMENTUM DATA")
    print("-" * 40)
    
    conn = sqlite3.connect(DB_PATH)
    momentum_data = compute_momentum_data(conn)
    print(f"  Momentum data computed for {len(momentum_data['teams'])} teams")
    
    # -------------------------------------------------------------------------
    # PART 3: CLUTCH INDEX DATA (from nba_pbp.db)
    # -------------------------------------------------------------------------
    print()
    print("PART 3: CLUTCH INDEX DATA")
    print("-" * 40)
    
    clutch_index_data = compute_clutch_index_data(conn)
    print(f"  Clutch index computed for {len(clutch_index_data['games'])} games")
    
    conn.close()
    
    # -------------------------------------------------------------------------
    # PART 4: WIN PROBABILITY SWINGS (from espn_wp.db)
    # -------------------------------------------------------------------------
    print()
    print("PART 4: WIN PROBABILITY SWINGS")
    print("-" * 40)
    
    wp_swings_data = compute_wp_swings(top_n=100)
    print(f"  Top {len(wp_swings_data['swings'])} WP swings computed")
    print(f"  Player leaderboard: {len(wp_swings_data['player_leaderboard'])} players")
    
    # -------------------------------------------------------------------------
    # PART 5: YOUTUBE LINKS FOR TOP WP SWINGS (incremental)
    # -------------------------------------------------------------------------
    print()
    print("PART 5: YOUTUBE LINKS")
    print("-" * 40)
    
    # Load existing unified_display.json to get cached YouTube data
    existing_youtube = None
    try:
        with open(OUTPUT_PATH, "r") as f:
            existing_unified = json.load(f)
            existing_youtube = existing_unified.get("_wp_swings_youtube")
            if existing_youtube:
                print(f"  Loaded {len(existing_youtube.get('plays', []))} cached YouTube entries")
    except FileNotFoundError:
        print("  No existing unified_display.json (first run)")
    except Exception as e:
        print(f"  Could not load existing data: {e}")
    
    # Search YouTube (incremental - only new swings)
    wp_swings_youtube = compute_wp_swings_youtube(
        swings=wp_swings_data["swings"],
        existing_youtube=existing_youtube,
        top_n=30
    )
    
    # -------------------------------------------------------------------------
    # PART 6: GAME EXCITEMENT INDEX (entropy integral)
    # -------------------------------------------------------------------------
    print()
    print("PART 6: GAME EXCITEMENT INDEX")
    print("-" * 40)
    
    excitement_data = compute_game_excitement()
    print(f"  Excitement computed for {len(excitement_data['games'])} games")
    
    # -------------------------------------------------------------------------
    # MERGE INTO UNIFIED OUTPUT
    # -------------------------------------------------------------------------
    print()
    print("MERGING DATA")
    print("-" * 40)
    
    # Start with display_data (has team data + _league, _clusters, _timeout_rankings)
    unified = display_data.copy()
    
    # Add momentum under _momentum
    unified["_momentum"] = momentum_data
    
    # Add clutch index under _clutch_index
    unified["_clutch_index"] = clutch_index_data
    
    # Add WP swings under _wp_swings
    unified["_wp_swings"] = wp_swings_data
    
    # Add YouTube data under _wp_swings_youtube
    if wp_swings_youtube:
        unified["_wp_swings_youtube"] = wp_swings_youtube
    
    # Add excitement data under _game_excitement
    unified["_game_excitement"] = excitement_data
    
    # Add meta
    unified["_meta"] = {
        "generated": datetime.now().isoformat(),
        "sources": ["display_data", "momentum_data", "clutch_index_data", "wp_swings_data", "wp_swings_youtube", "game_excitement"],
        "total_teams": len([k for k in unified.keys() if not k.startswith("_")]),
        "total_games": clutch_index_data["meta"]["parameters"]  # Just reference the params
    }
    
    # -------------------------------------------------------------------------
    # SAVE
    # -------------------------------------------------------------------------
    print(f"\nSaving {OUTPUT_PATH}...")
    with open(OUTPUT_PATH, "w") as f:
        json.dump(unified, f)
    
    # Compute file size
    import os
    file_size = os.path.getsize(OUTPUT_PATH) / (1024 * 1024)
    print(f"Saved unified data ({file_size:.1f} MB)")
    
    # -------------------------------------------------------------------------
    # VERIFICATION
    # -------------------------------------------------------------------------
    print()
    print("=" * 70)
    print("VERIFICATION")
    print("=" * 70)
    
    # Check key paths exist
    print("\nKey path verification:")
    
    test_team = "OKC"
    if test_team in unified:
        print(f"  ✓ {test_team} exists at top level")
        print(f"  ✓ {test_team}.clutch (display) = {len(unified[test_team].get('clutch', {}).get('diff', []))} diff points")
        print(f"  ✓ {test_team}.periods.all.games = {unified[test_team].get('periods', {}).get('all', {}).get('games', 0)}")
    
    if "_momentum" in unified:
        print(f"  ✓ _momentum exists")
        print(f"  ✓ _momentum.teams.{test_team}.clutch (velocity) exists = {'clutch' in unified['_momentum']['teams'].get(test_team, {})}")
    
    if "_clutch_index" in unified:
        print(f"  ✓ _clutch_index exists")
        print(f"  ✓ _clutch_index.team_summary.{test_team} = {unified['_clutch_index']['team_summary'].get(test_team, {})}")
        print(f"  ✓ _clutch_index.games count = {len(unified['_clutch_index']['games'])}")
    
    if "_wp_swings" in unified:
        print(f"  ✓ _wp_swings exists")
        print(f"  ✓ _wp_swings.swings count = {len(unified['_wp_swings']['swings'])}")
        print(f"  ✓ _wp_swings.player_leaderboard count = {len(unified['_wp_swings']['player_leaderboard'])}")
    
    if "_wp_swings_youtube" in unified:
        print(f"  ✓ _wp_swings_youtube exists")
        print(f"  ✓ _wp_swings_youtube.plays count = {len(unified['_wp_swings_youtube']['plays'])}")
        with_video = sum(1 for p in unified['_wp_swings_youtube']['plays'] if p.get('youtube_url'))
        print(f"  ✓ _wp_swings_youtube with videos = {with_video}/{len(unified['_wp_swings_youtube']['plays'])}")
    
    if "_game_excitement" in unified:
        print(f"  ✓ _game_excitement exists")
        print(f"  ✓ _game_excitement.games count = {len(unified['_game_excitement']['games'])}")
        if unified['_game_excitement']['games']:
            top = unified['_game_excitement']['games'][0]
            print(f"  ✓ Most exciting: {top['matchup']} ({top['date']}) - {top['excitement_raw']} bit-min")
    
    print("\nNo key clashes - all data preserved under separate paths!")
    print()
    print("=" * 70)
    print("DONE")
    print("=" * 70)


if __name__ == "__main__":
    main()
