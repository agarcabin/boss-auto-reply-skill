"""Boss 回复自动化 daily cloud mapping window."""
import argparse
import ctypes
from pathlib import Path
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

from cloud import Cloud, DEFAULT_FALLBACK_REPLIES, FALLBACK_REPLY_LIMIT, REPLY_STYLES
from fallback_catalog import fallback_key, local_lines, read_cache
from company_match import choose_cloud_position, greeting_positions, match_cloud_company, position_choices
from daily import fingerprint, normalize_inventory, today, validate_mapping
from preferences import DEFAULT_ROOT, Preferences
import reply


BG = '#f3f6f8'
INK = '#173044'
MUTED = '#667a89'
NAVY = '#123d5a'
TEAL = '#0b7f8f'
BORDER = '#d8e2e8'
HEADER_BG = '#eaf1f5'
MAX_VISIBLE_ROWS = 5.5
AUTO_START_SECONDS = 300
DEFAULT_COMPANY_ALIASES = {
    '无锡星驱动力科技': '05 吉利桐乡',
    '无锡星驱动力': '05 吉利桐乡',
    '无锡星驱': '05 吉利桐乡',
    '美硕科技': '10 温州美硕',
}
TABLE_COLUMNS = (
    ('开启', 0, 72),
    ('BOSS 岗位名称 / 状态', 3, 300),
    ('云端企业', 2, 210),
    ('云端岗位', 2, 210),
)


def visible_row_count(job_count):
    return min(float(max(int(job_count), 1)), MAX_VISIBLE_ROWS)


class MappingWindow:
    def __init__(self, root, inventory_path, state=None, settings=False):
        self.root = root
        self.state = Path(state or reply.STATE)
        self.inventory = reply.load(inventory_path)
        if not self.inventory.get('inventory_hash'):
            self.inventory = normalize_inventory(self.inventory)
        self.settings_mode = settings
        self.cfg = reply.config()
        self.config_root = Path(self.cfg.get('job_config_root') or DEFAULT_ROOT).expanduser()
        self.preferences = Preferences(self.config_root)
        self.cloud_catalog = {}
        self.greeting_catalog = {}
        self.greeting_catalog_unavailable = False
        self.projects = []
        self.boss_jobs = {}
        self.company_scan_error = ''
        self.auto_matched = 0
        self.rows = []
        self.reply_preferences_window = None
        self.cloud_ready = False
        self.auto_started = False
        self.auto_start_deadline = None if settings else time.monotonic() + AUTO_START_SECONDS
        self._configure_window()
        self._build()
        self.root.after_idle(self._fit_window_height)
        threading.Thread(target=self.fetch_cloud, daemon=True).start()
        self.root.after(1000, self.poll_startup)
        self.root.after(500, self.poll_auto_start)

    def _configure_window(self):
        self.root.title('Boss 回复自动化 · 挂机设置' if self.settings_mode
                        else 'Boss 回复自动化 · 今日岗位对应')
        self.root.configure(bg=BG)
        self.root.geometry('1120x1')
        self.root.minsize(940, 1)
        style = ttk.Style(self.root)
        if 'vista' in style.theme_names():
            style.theme_use('vista')
        style.configure('Mapping.TCombobox', padding=5)
        style.configure('Mapping.TCheckbutton', background='#ffffff')

    def _build(self):
        header = tk.Frame(self.root, bg=NAVY, height=126)
        header.pack(fill='x')
        header.pack_propagate(False)
        header.grid_columnconfigure(0, weight=1)
        tk.Label(header, text='Boss 回复自动化', bg=NAVY, fg='white',
                 font=('Microsoft YaHei UI', 20, 'bold')).grid(
                     row=0, column=0, sticky='w', padx=28, pady=(18, 3))
        tk.Label(header, text=('实时调整挂机的 BOSS 岗位与云端对应，保存后立即生效'
                               if self.settings_mode
                               else '确认今日 BOSS 岗位对应的云端企业及岗位'),
                 bg=NAVY, fg='#c9dbe7', font=('Microsoft YaHei UI', 10)).grid(
                     row=1, column=0, sticky='w', padx=28, pady=(0, 14))

        content = tk.Frame(self.root, bg=BG)
        content.pack(fill='both', expand=True, padx=24, pady=18)

        meta = tk.Frame(content, bg='#ffffff', highlightbackground=BORDER, highlightthickness=1)
        meta.pack(fill='x')
        tk.Label(meta, text=f"{self.inventory['date']}   BOSS账号：{self.inventory['account']}",
                 bg='#ffffff', fg=INK, font=('Microsoft YaHei UI', 10, 'bold')).pack(side='left', padx=16, pady=13)
        tk.Label(meta, text=f'共 {len(self.inventory["jobs"])} 个在招或待核实岗位',
                 bg='#ffffff', fg=MUTED, font=('Microsoft YaHei UI', 9)).pack(side='right', padx=16)

        path_card = tk.Frame(content, bg='#eaf2f6')
        path_card.pack(fill='x', pady=(10, 0))
        tk.Label(path_card, text='回复配置目录', bg='#eaf2f6', fg=MUTED,
                 font=('Microsoft YaHei UI', 9, 'bold')).pack(side='left', padx=(14, 8), pady=9)
        tk.Label(path_card, text=str(self.config_root), bg='#eaf2f6', fg=INK,
                 font=('Consolas', 9)).pack(side='left', pady=9)
        tk.Label(path_card, text='已自动创建', bg='#d8eee9', fg='#146b5b',
                 font=('Microsoft YaHei UI', 8, 'bold'), padx=8, pady=2).pack(side='right', padx=14)

        preferences = tk.Frame(content, bg='#ffffff', highlightbackground=BORDER, highlightthickness=1)
        preferences.pack(fill='x', pady=(10, 0))
        self.reply_preferences_summary = tk.StringVar(value=self.reply_preferences_text(self.cfg))
        tk.Label(preferences, textvariable=self.reply_preferences_summary, bg='white', fg=INK,
                 font=('Microsoft YaHei UI', 10)).pack(side='left', padx=16, pady=10)
        ttk.Button(preferences, text='回复偏好…', command=self.open_reply_preferences).pack(
            side='right', padx=14, pady=8)

        self.auto_update_stable = tk.BooleanVar(value=self.cfg.get('auto_update_stable', True))
        ttk.Checkbutton(preferences, text='自动更新正式版', variable=self.auto_update_stable,
                        command=self.save_auto_update).pack(side='right', padx=(6, 0), pady=8)

        self.message = tk.StringVar(value='配置加载中，请稍后...')
        self.message_label = tk.Label(content, textvariable=self.message, bg=BG, fg=MUTED,
                                      anchor='w', font=('Microsoft YaHei UI', 9))
        self.message_label.pack(fill='x', pady=(10, 8))

        table_card = tk.Frame(content, bg='#ffffff', highlightbackground=BORDER, highlightthickness=1)
        head = tk.Frame(table_card, bg=HEADER_BG)
        head.pack(fill='x')
        for column, (text, weight, minsize) in enumerate(TABLE_COLUMNS):
            head.grid_columnconfigure(column, weight=weight, minsize=minsize)
            tk.Label(head, text=text, bg=HEADER_BG, fg=INK,
                     anchor='w', font=('Microsoft YaHei UI', 9, 'bold')).grid(
                         row=0, column=column, sticky='ew',
                         padx=(14 if column == 0 else (0 if column == 1 else 8), 8), pady=10)

        canvas = tk.Canvas(table_card, bg='#ffffff', highlightthickness=0)
        scrollbar = ttk.Scrollbar(table_card, orient='vertical', command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        self.canvas = canvas
        self.scrollbar = scrollbar
        if len(self.inventory['jobs']) > 5:
            scrollbar.pack(side='right', fill='y')
        canvas.pack(side='left', fill='both', expand=True)
        self.body = tk.Frame(canvas, bg='#ffffff')
        window_id = canvas.create_window((0, 0), window=self.body, anchor='nw')
        self.body.bind('<Configure>', lambda event: canvas.configure(scrollregion=canvas.bbox('all')))
        canvas.bind('<Configure>', lambda event: canvas.itemconfigure(window_id, width=event.width))
        for column, (_, weight, minsize) in enumerate(TABLE_COLUMNS):
            self.body.grid_columnconfigure(column, weight=weight, minsize=minsize)

        for index, boss in enumerate(self.inventory['jobs']):
            self._add_row(index, boss)

        footer = tk.Frame(content, bg=BG)
        footer.pack(side='bottom', fill='x', pady=(12, 0))
        tk.Label(footer, text='未开启的岗位不会自动回复。保存后仍需通过原生页面就绪检查。',
                 bg=BG, fg=MUTED, font=('Microsoft YaHei UI', 9)).pack(side='left')
        tk.Button(footer, text='关闭' if self.settings_mode else '取消', command=self.root.destroy,
                  bg='#ffffff', fg=INK, activebackground='#edf2f5', relief='solid',
                  bd=1, padx=18, pady=7).pack(side='right')
        self.save_button = tk.Button(footer, text='保存设置' if self.settings_mode else '开始挂机',
                                     command=self.save,
                                     bg=TEAL, fg='white', activebackground='#086c79',
                                     activeforeground='white', disabledforeground='#d9f0f3',
                                     relief='flat', padx=20, pady=8,
                                     state='disabled', font=('Microsoft YaHei UI', 9, 'bold'))
        self.save_button.pack(side='right', padx=(0, 10))
        table_card.pack(fill='both', expand=True)

    @staticmethod
    def reply_preferences_text(cfg):
        style = cfg.get('reply_style') or REPLY_STYLES[0]
        return f'回复风格  {style}    ·    云端与本地保底话术'

    def save_auto_update(self):
        cfg = reply.config()
        cfg['auto_update_stable'] = self.auto_update_stable.get()
        try:
            reply.save(reply.STATE / 'config.json', cfg)
        except OSError:
            self.auto_update_stable.set(self.cfg.get('auto_update_stable', True))
            self.message.set('自动更新设置保存失败')
            return
        self.cfg['auto_update_stable'] = cfg['auto_update_stable']

    def open_reply_preferences(self):
        if self.reply_preferences_window is not None:
            self.reply_preferences_window.focus_set()
            return
        try:
            cfg = reply.config()
        except (OSError, ValueError) as exc:
            messagebox.showerror('读取回复偏好失败', str(exc), parent=self.root)
            return
        if cfg.get('account') != self.inventory['account']:
            messagebox.showerror('读取回复偏好失败', 'BOSS 账号已切换，请重新打开设置。', parent=self.root)
            return
        window = tk.Toplevel(self.root, bg=BG)
        self.reply_preferences_window = window
        window.title('回复偏好')
        window.transient(self.root)
        window.minsize(660, 540)
        window.grab_set()
        panel = ttk.Frame(window, padding=18)
        panel.pack(fill='both', expand=True)
        controls = ttk.Frame(panel)
        controls.pack(fill='x', pady=(0, 14))
        ttk.Label(controls, text='回复风格').pack(side='left', padx=(0, 12))
        saved_style = cfg.get('reply_style')
        style = tk.StringVar(window, value=saved_style if saved_style in REPLY_STYLES else REPLY_STYLES[0])
        style_box = ttk.Combobox(controls, textvariable=style, values=REPLY_STYLES,
                                 state='readonly', style='Mapping.TCombobox')
        style_box.pack(side='left')

        cache = read_cache(self.state / 'shared-fallback-replies.json')
        shared = cache or []
        custom = local_lines(cfg, shared, DEFAULT_FALLBACK_REPLIES)
        disabled = set(cfg.get('fallback_disabled') or [])
        status = tk.StringVar(window, value='正在同步云端话术…')
        ttk.Label(panel, textvariable=status).pack(anchor='w', pady=(0, 5))
        templates = ttk.Frame(panel)
        templates.pack(fill='both', expand=True)
        canvas = tk.Canvas(templates, bg=BG, highlightthickness=0, height=290)
        scrollbar = ttk.Scrollbar(templates, orient='vertical', command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side='right', fill='y')
        canvas.pack(side='left', fill='both', expand=True)
        rows = ttk.Frame(canvas)
        body = canvas.create_window((0, 0), window=rows, anchor='nw')
        rows.bind('<Configure>', lambda _event: canvas.configure(scrollregion=canvas.bbox('all')))
        canvas.bind('<Configure>', lambda event: canvas.itemconfigure(body, width=event.width))
        error = tk.StringVar(window)
        tk.Label(panel, textvariable=error, bg=BG, fg='#a05b10', anchor='w').pack(fill='x', pady=(3, 3))

        def toggle(key, value):
            if value.get():
                disabled.discard(key)
            else:
                disabled.add(key)

        def remove(line):
            custom.remove(line)
            disabled.discard(fallback_key(line))
            render()

        def render():
            for child in rows.winfo_children():
                child.destroy()
            for label, lines, editable in (('云端统一话术', shared, False), ('本地自定义', custom, True)):
                ttk.Label(rows, text=label).pack(anchor='w', pady=(8, 3))
                if not lines:
                    ttk.Label(rows, text='暂无话术').pack(anchor='w', padx=8)
                for line in lines:
                    row = ttk.Frame(rows)
                    row.pack(fill='x', pady=2)
                    key = fallback_key(line)
                    choice = tk.BooleanVar(window, value=key not in disabled)
                    check = ttk.Checkbutton(row, variable=choice,
                                            command=lambda key=key, choice=choice: toggle(key, choice))
                    check.choice = choice
                    check.pack(side='left')
                    ttk.Label(row, text=line, wraplength=475, justify='left').pack(side='left', fill='x', expand=True)
                    if editable:
                        ttk.Button(row, text='删除', command=lambda line=line: remove(line)).pack(side='right')

        add_row = ttk.Frame(panel)
        add_row.pack(fill='x', pady=(7, 0))
        new_line = tk.StringVar(window)
        entry = ttk.Entry(add_row, textvariable=new_line)
        entry.pack(side='left', fill='x', expand=True)

        def add(_event=None):
            line = new_line.get().strip()
            key = fallback_key(line)
            if not key or len(line) > FALLBACK_REPLY_LIMIT:
                error.set(f'请输入一条 {FALLBACK_REPLY_LIMIT} 字符以内的话术。')
            elif any(fallback_key(text) == key for text in [*shared, *custom]):
                error.set('这条话术已存在。')
            else:
                custom.append(line)
                new_line.set('')
                error.set('')
                render()

        ttk.Button(add_row, text='添加本地话术', command=add).pack(side='right', padx=(6, 0))
        entry.bind('<Return>', add)
        render()

        def close(_event=None):
            self.reply_preferences_window = None
            window.destroy()

        def save_preferences():
            try:
                current = reply.save_reply_preferences(
                    self.inventory['account'], style.get(), '\n'.join(custom),
                    shared=shared, disabled=disabled)
            except (OSError, ValueError) as exc:
                error.set(str(exc))
                return
            self.cfg = current
            self.reply_preferences_summary.set(self.reply_preferences_text(current))
            close()

        buttons = ttk.Frame(panel)
        buttons.pack(fill='x')
        ttk.Button(buttons, text='取消', command=close).pack(side='right')
        save_button = ttk.Button(buttons, text='保存回复偏好', command=save_preferences, state='disabled')
        save_button.pack(side='right', padx=(0, 8))
        window.protocol('WM_DELETE_WINDOW', close)
        window.bind('<Escape>', close)

        def apply_catalog(result):
            if self.reply_preferences_window is not window:
                return
            if result is not None:
                shared[:] = result
                custom[:] = local_lines({'fallback_local_replies': custom}, shared, DEFAULT_FALLBACK_REPLIES)
            status.set(f'云端统一话术 {len(shared)} 条' if result is not None
                       else ('云端暂不可用，显示上次同步的清单' if cache is not None else '云端暂不可用'))
            render()
            save_button.configure(state='normal')

        def fetch_catalog():
            try:
                result = Cloud(dict(cfg, state_dir=str(self.state))).shared_fallback_catalog()
            except ValueError:
                result = None
            self.root.after(0, apply_catalog, result)

        threading.Thread(target=fetch_catalog, daemon=True).start()
        style_box.focus_set()

    def _fit_window_height(self):
        self.canvas.configure(height=1)
        self.root.update_idletasks()
        base_height = max(1, self.root.winfo_reqheight() - self.canvas.winfo_reqheight())
        row_height = max(1, round(self.body.winfo_reqheight() / max(len(self.rows), 1)))
        visible = visible_row_count(len(self.rows))
        body_height = max(1, round(row_height * visible))
        self.canvas.configure(height=body_height)
        self.root.update_idletasks()
        height = max(1, base_height + body_height)
        self.root.minsize(940, height)
        x = max(0, (self.root.winfo_screenwidth() - 1120) // 2)
        y = max(0, (self.root.winfo_screenheight() - height) // 2)
        self.root.geometry(f'1120x{height}+{x}+{y}')

    def _add_row(self, index, boss):
        background = '#ffffff' if index % 2 == 0 else '#f8fafb'
        grid_row = index * 2

        enabled = tk.BooleanVar(value=False)
        cloud = tk.StringVar()
        position = tk.StringVar()
        check = tk.Checkbutton(self.body, variable=enabled, bg=background, activebackground=background)
        check.grid(row=grid_row, column=0, padx=(16, 8), pady=16, sticky='w')
        if boss['status'] != 'active':
            check.configure(state='disabled')

        status = '' if boss['status'] == 'active' else '上架状态待核实'
        if boss.get('visibility_warning'):
            status = '曝光受限' if not status else status + ' · 曝光受限'
        title_box = tk.Frame(self.body, bg=background)
        title_box.grid(row=grid_row, column=1, sticky='ew', padx=(0, 8), pady=10)
        tk.Label(title_box, text=str(boss['title']).strip(), bg=background, fg=INK, anchor='w',
                 font=('Microsoft YaHei UI', 10, 'bold')).pack(anchor='w')
        if status:
            tk.Label(title_box, text=status, bg=background,
                     fg='#a05b10' if boss.get('visibility_warning') else MUTED,
                     anchor='w', font=('Microsoft YaHei UI', 8)).pack(anchor='w', pady=(3, 0))
        company_label = tk.Label(title_box, text='BOSS企业：读取中...', bg=background,
                                 fg=MUTED, anchor='w', font=('Microsoft YaHei UI', 8))
        company_label.pack(anchor='w', pady=(2, 0))

        company_box = ttk.Combobox(self.body, textvariable=cloud, state='disabled',
                                   style='Mapping.TCombobox')
        company_box.grid(row=grid_row, column=2, sticky='ew', padx=8, pady=16)
        position_wrap = tk.Frame(self.body, bg=background)
        position_wrap.grid(row=grid_row, column=3, sticky='ew', padx=(8, 16), pady=10)
        position_box = ttk.Combobox(position_wrap, textvariable=position, state='disabled',
                                    style='Mapping.TCombobox')
        position_box.pack(fill='x')
        position_hint = tk.Label(position_wrap, bg=background, fg=MUTED, justify='left',
                                 wraplength=290, font=('Microsoft YaHei UI', 8))
        tk.Frame(self.body, bg=BORDER, height=1).grid(
            row=grid_row + 1, column=0, columnspan=4, sticky='ew')
        record = {'boss': boss, 'enabled': enabled, 'cloud': cloud, 'position': position,
                  'check': check, 'company_box': company_box, 'position_box': position_box,
                  'company_label': company_label, 'position_hint': position_hint}
        check.configure(command=lambda row=record: self.persist_row(row))
        company_box.bind('<<ComboboxSelected>>', lambda event, row=record: self.change_company(row))
        position_box.bind('<<ComboboxSelected>>', lambda event, row=record: self.persist_row(row))
        self.rows.append(record)

    def fetch_cloud(self):
        try:
            cloud = Cloud(self.cfg)
            cloud.health()
            catalog = cloud.catalog()
            self.cloud_catalog = {
                item['name']: [position['name'] for position in item['positions']]
                for item in catalog['companies']
            }
            self.projects = sorted(self.cloud_catalog)
            self.cloud_ready = cloud.capabilities().get('stateless_hr_reply') == 1
            try:
                self.greeting_catalog = cloud.greeting_catalog()
            except (OSError, ValueError):
                self.greeting_catalog_unavailable = True
            try:
                from native_uia import Bridge
                result = Bridge(self.cfg).job_companies()
                self.boss_jobs = {
                    item['title']: item for item in result.get('jobs', [])
                    if item.get('title') and item.get('company')
                }
            except Exception as exc:
                self.company_scan_error = str(exc)
            self.root.after(0, self.cloud_loaded)
        except Exception:
            self.root.after(0, lambda: self.message.set('云端知识库连接失败，暂不能启动自动化。'))

    def cloud_loaded(self):
        aliases = dict(DEFAULT_COMPANY_ALIASES)
        aliases.update(self.preferences.company_aliases(self.inventory['account']))
        self.auto_matched = 0
        for row in self.rows:
            row['company_box']['values'] = self.projects
            row['company_box'].configure(state='readonly')
            card = self.boss_jobs.get(row['boss']['title'])
            if card:
                row['company_label'].configure(
                    text=f"BOSS企业：{card['company']} · {card['city']}")
            else:
                row['company_label'].configure(text='BOSS企业：未读取到')
            saved = self.saved_choice(row['boss'])
            if saved.get('cloud_company') in self.cloud_catalog:
                row['cloud'].set(saved['cloud_company'])
                row['auto_filled'] = bool(saved.get('auto_filled'))
                self.change_company(
                    row, preferred=('' if row['auto_filled']
                                    else saved.get('cloud_position', '')),
                    preferred_greeting=saved.get('greeting_position', ''), persist=False)
                row['enabled'].set(bool(saved.get('enabled')))
                continue
            boss_company = (card or {}).get('company', '')
            project = match_cloud_company(
                boss_company, self.projects, aliases=aliases)
            if not project:
                row['position_box']['values'] = []
                row['position_box'].configure(state='disabled')
                continue
            position = choose_cloud_position(
                row['boss']['title'], self.cloud_catalog[project])
            row['cloud'].set(project)
            self.change_company(row, preferred=position, persist=False)
            row['enabled'].set(row['boss'].get('status') == 'active')
            self.persist_row(row, auto_filled=True)
            self.auto_matched += 1
        self.update_ready()

    def saved_choice(self, boss):
        saved = self.preferences.get(self.inventory['account'], boss)
        if saved:
            return saved
        previous = self.state / 'last-mapping.json'
        if not previous.exists():
            return {}
        data = reply.load(previous)
        if data.get('account') != self.inventory['account']:
            return {}
        matches = [record for record in data.get('mappings', []) if record.get('title') == boss['title']]
        if len(matches) != 1:
            return {}
        return {'cloud_company': matches[0].get('cloud_project'),
                'cloud_position': matches[0].get('cloud_position'),
                'greeting_position': matches[0].get('greeting_position', ''),
                'enabled': matches[0].get('enabled', False)}

    def change_company(self, row, preferred='', persist=True, preferred_greeting=''):
        company = row['cloud'].get()
        positions = self.cloud_catalog.get(company, [])
        options = position_choices(company, positions, self.greeting_catalog)
        row['position_options'] = options
        row['position_box']['values'] = tuple(options)
        row['position_box'].configure(state='readonly' if positions else 'disabled')
        if hint := row.get('position_hint'):
            selectable = {greeting for _, greeting in options.values()}
            names = [name for name in greeting_positions(company, self.greeting_catalog)
                     if name not in selectable]
            if names:
                hint.configure(text='招呼配置参考（回复库未对应）：' + '、'.join(names))
                hint.pack(anchor='w', pady=(3, 0))
            else:
                hint.pack_forget()
        selected = (preferred if preferred in positions
                    else choose_cloud_position(row['boss']['title'], positions))
        restored = next((label for label, (target, greeting) in options.items()
                         if preferred_greeting and target == preferred and greeting == preferred_greeting), '')
        row['position'].set(restored or selected)
        if persist:
            self.persist_row(row)

    def persist_row(self, row, auto_filled=False):
        row['auto_filled'] = auto_filled
        card = self.boss_jobs.get(row['boss']['title'], {})
        target, greeting = self.selected_position(row)
        self.preferences.update(
            self.inventory['account'], row['boss'],
            cloud_company=row['cloud'].get(), cloud_position=target, greeting_position=greeting,
            enabled=row['enabled'].get(), confirmed=False,
            boss_company=card.get('company', ''), auto_filled=auto_filled)
        self.update_ready()

    def selected_position(self, row):
        return row.get('position_options', {}).get(row['position'].get(), ('', ''))

    def update_ready(self):
        if not self.cloud_ready:
            self.save_button.configure(state='disabled')
            return
        valid = any(row['enabled'].get() and row['cloud'].get() in self.cloud_catalog
                    and self.selected_position(row)[0] in self.cloud_catalog[row['cloud'].get()]
                    for row in self.rows)
        self.save_button.configure(state='normal' if valid else 'disabled')
        if valid:
            summary = f'云端知识库已连接，共 {len(self.projects)} 家企业。'
            if self.greeting_catalog_unavailable:
                summary += '招呼配置岗位暂不可用。'
            elif self.greeting_catalog:
                summary += '岗位下拉框已加入招呼配置的可用参考项。'
            if self.auto_matched:
                summary += f'已自动匹配 {self.auto_matched} 个未选择岗位。'
            if self.company_scan_error:
                summary += '职位管理企业读取不完整，请核对。'
            self.message.set(summary + '确认后保存并开始。')
            self.message_label.configure(fg='#146b5b')
        else:
            message = '请开启至少一个岗位，并选择云端企业和云端岗位。'
            if self.company_scan_error:
                message += ' 职位管理企业读取失败。'
            self.message.set(message)
            self.message_label.configure(fg=MUTED)

    def save(self, automatic=False):
        if self.reply_preferences_window is not None:
            return
        try:
            self.auto_started = True
            choices = [{
                'boss_key': row['boss']['key'],
                'enabled': row['enabled'].get(),
                'cloud_project': row['cloud'].get(),
                'cloud_position': self.selected_position(row)[0],
                'greeting_position': self.selected_position(row)[1],
            } for row in self.rows]
            mapping = validate_mapping(self.inventory, self.cloud_catalog, choices, self.config_root)
            mapping['config_root'] = str(self.config_root)
            mapping['job_enabled'] = {
                row['title']: bool(row.get('enabled'))
                for row in mapping['mappings']
            }
            mapping['enabled_jobs'] = [
                row['title'] for row in mapping['mappings'] if row.get('enabled')
            ]
            mapping['disabled_jobs'] = [
                row['title'] for row in mapping['mappings'] if not row.get('enabled')
            ]
            path = self.state / 'daily' / (today() + '-' + fingerprint(mapping['account'])[:12] + '.json')
            reply.save(path, mapping)
            reply.save(self.state / 'last-mapping.json', mapping)
            for row in self.rows:
                card = self.boss_jobs.get(row['boss']['title'], {})
                target, greeting = self.selected_position(row)
                self.preferences.set_company_alias(
                    self.inventory['account'], card.get('company', ''),
                    row['cloud'].get())
                self.preferences.update(
                    self.inventory['account'], row['boss'],
                    cloud_company=row['cloud'].get(), cloud_position=target, greeting_position=greeting,
                    enabled=row['enabled'].get(), confirmed=True,
                    boss_company=card.get('company', ''),
                    auto_filled=row.get('auto_filled', False))
            cfg = reply.config()
            cfg['job_config_root'] = str(self.config_root)
            cfg['cloud_mapping_preferences'] = str(self.preferences.path)
            cfg['daily_mapping_file'] = str(path)
            cfg['allowed_jobs'] = sorted({row['cloud_project'] for row in mapping['mappings'] if row.get('enabled')})
            cfg['job_aliases'] = {row['title']: row['cloud_project'] for row in mapping['mappings'] if row.get('enabled')}
            cfg['job_enabled'] = mapping['job_enabled']
            cfg['enabled_jobs'] = mapping['enabled_jobs']
            cfg['disabled_jobs'] = mapping['disabled_jobs']
            cfg['mode'] = 'cloud'
            cfg['max_rounds'] = 0
            cfg['account'] = mapping['account']
            cfg['state_dir'] = str(self.state)
            cfg['automation_revision'] = str(time.time_ns())
            reply.save(self.state / 'config.json', cfg)
            if self.settings_mode:
                self.message.set('设置已保存，运行中的挂机已实时应用。')
            else:
                reply.save(self.state / 'start-request.json', {
                    'date': today(), 'account': mapping['account'], 'mapping_file': str(path),
                    'inventory_hash': mapping['inventory_hash'], 'send_authorized': True,
                    'state': 'requested'})
                self.message.set(('超过 5 分钟未操作，已按当前岗位对应自动开始。'
                                  if automatic else '已保存。正在检查原生页面，就绪后开始回复自动化。'))
            self.message_label.configure(fg='#146b5b')
            self.save_button.configure(state='disabled')
            if self.settings_mode:
                self.root.after(1200, self.root.destroy)
        except (OSError, ValueError, KeyError) as exc:
            self.auto_started = False
            messagebox.showerror('尚不能开始', str(exc), parent=self.root)

    def poll_startup(self):
        if self.settings_mode:
            return
        status = self.state / 'startup-status.json'
        try:
            if status.exists():
                data = reply.load(status)
                if (data.get('account') == self.inventory['account']
                        and data.get('message') and data.get('state') != 'mapping'):
                    self.message.set(data['message'])
                    self.message_label.configure(
                        fg='#a05b10' if data.get('state') in ('blocked', 'waiting_for_boss') else '#146b5b')
                    if data.get('state') in ('starting', 'started'):
                        self.root.after(500, self.root.destroy)
                        return
        except (OSError, ValueError):
            pass
        self.root.after(1000, self.poll_startup)

    def poll_auto_start(self):
        if self.settings_mode or self.auto_started or self.auto_start_deadline is None:
            return
        if self.reply_preferences_window is not None:
            self.root.after(500, self.poll_auto_start)
            return
        remaining = max(0, int(self.auto_start_deadline - time.monotonic() + .999))
        valid = self.cloud_ready and any(
            row['enabled'].get() and row['cloud'].get() in self.cloud_catalog
            and self.selected_position(row)[0] in self.cloud_catalog[row['cloud'].get()]
            for row in self.rows)
        if valid:
            if remaining:
                self.message.set(f'已恢复上次选择；{remaining} 秒内可手动调整，超时后自动开始。')
            elif not self.auto_started:
                self.message.set('超过 5 分钟未操作，正在按当前岗位对应自动开始。')
                self.message_label.configure(fg='#146b5b')
                self.root.after(300, lambda: self.save(automatic=True))
        elif remaining:
            self.message.set(f'请在 {remaining} 秒内开启至少一个岗位；没有完整映射时不会自动发送。')
        self.root.after(500, self.poll_auto_start)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--inventory', required=True)
    parser.add_argument('--state-dir', type=Path, default=reply.STATE)
    parser.add_argument('--settings', action='store_true')
    args = parser.parse_args()
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        pass
    root = tk.Tk()
    try:
        MappingWindow(root, args.inventory, state=args.state_dir, settings=args.settings)
    except Exception as exc:
        root.withdraw()
        messagebox.showerror('Boss 回复自动化', f'岗位对应窗口无法启动：{exc}')
        return
    root.mainloop()


if __name__ == '__main__':
    main()
