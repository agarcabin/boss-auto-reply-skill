"""Match BOSS job-card companies to the scoped cloud catalog."""
from __future__ import annotations

from difflib import SequenceMatcher
import re


COMPANY_NOISE = (
    '有限责任公司', '有限公司', '股份有限公司', '集团', '公司',
    '科技', '动力', '电子', '电器', '智能', '实业', '制造',
)
PLACE_NOISE = (
    '浙江', '江苏', '福建', '宁波', '温州', '海曙', '镇海',
    '无锡', '桐乡', '宜兴', '上海', '杭州', '苏州', '常州',
)


def compact(value):
    return re.sub(r'[\s·•,，。()（）\-—_/]+', '', str(value or '')).lower()


def company_core(value):
    text = compact(value)
    text = re.sub(r'^\d+', '', text)
    for token in COMPANY_NOISE + PLACE_NOISE:
        text = text.replace(token, '')
    return text


def match_cloud_company(boss_company, projects, aliases=None):
    """Return one unambiguous cloud company, otherwise None."""
    boss = compact(boss_company)
    if not boss:
        return None
    alias_map = {compact(key): value for key, value in (aliases or {}).items()}
    if boss in alias_map and alias_map[boss] in projects:
        return alias_map[boss]

    boss_core = company_core(boss_company)
    if len(boss_core) < 2:
        return None
    ranked = []
    for project in projects:
        project_core = company_core(project)
        if len(project_core) < 2:
            continue
        if project_core in boss_core or boss_core in project_core:
            score = min(len(project_core), len(boss_core)) / max(len(project_core), len(boss_core))
            score = 0.72 + 0.28 * score
        else:
            score = SequenceMatcher(None, boss_core, project_core).ratio()
        if score >= 0.72:
            ranked.append((score, project))
    ranked.sort(reverse=True)
    if not ranked:
        return None
    if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < 0.08:
        return None
    return ranked[0][1]


def choose_cloud_position(job_title, positions):
    """Select only a company's sole position; multiple positions need input."""
    positions = [str(position) for position in positions if str(position).strip()]
    return positions[0] if len(positions) == 1 else ''


def greeting_positions(company, greeting_catalog):
    source = match_cloud_company(company, greeting_catalog, {
        '05 吉利桐乡': '05 桐乡星驱科技',
    })
    if not source:
        return []
    return list(dict.fromkeys(name.strip() for name in greeting_catalog[source]
                              if isinstance(name, str) and name.strip()))


def position_choices(company, knowledge_positions, greeting_catalog):
    """Offer greeting names only where a valid reply target can be resolved."""
    knowledge = dict.fromkeys(knowledge_positions)
    choices = {name: (name, '') for name in knowledge}
    for name in greeting_positions(company, greeting_catalog):
        matches = [position for position in knowledge if compact(position) == compact(name)]
        if len(matches) == 1:
            choices[name] = (matches[0], name)
        elif not matches and '综合岗位' in knowledge and name not in choices:
            choices[f'{name}（综合岗位资料）'] = ('综合岗位', name)
    return choices
