import copy
import hashlib
import json
import shutil
from datetime import datetime
from pathlib import Path

from plugin_sdk import Plugin, run


EXPRESSION_SUFFIX = '.exp3.json'
MODEL_SUFFIX = '.model3.json'
PREFERRED_EXPRESSION_DIR = 'expressions'
PROCESSING_STATE_VERSION = 3


def is_expression_file(path):
    return path.is_file() and path.name.lower().endswith(EXPRESSION_SUFFIX)


def is_model_file(path):
    return path.is_file() and path.name.lower().endswith(MODEL_SUFFIX)


def strip_expression_suffix(filename):
    if filename.lower().endswith(EXPRESSION_SUFFIX):
        return filename[:-len(EXPRESSION_SUFFIX)]
    return Path(filename).stem


def normalize_bool(value, default=False):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {'1', 'true', 'yes', 'on'}:
            return True
        if normalized in {'0', 'false', 'no', 'off'}:
            return False
    if value is None:
        return default
    return bool(value)


def normalize_csv(value, default):
    if isinstance(value, str):
        items = [item.strip() for item in value.split(',') if item.strip()]
        return items or list(default)
    if isinstance(value, (list, tuple, set)):
        items = [str(item).strip() for item in value if str(item).strip()]
        return items or list(default)
    return list(default)


def stable_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


class Exp3ModelProcessorPlugin(Plugin):

    def __init__(self):
        super().__init__()
        self.plugin_dir = Path(__file__).resolve().parent
        self.live2d_root = self.plugin_dir.parents[2]
        self._has_run = False
        self._backup_root = None
        self._backed_up_files = set()

    async def on_start(self):
        if self._has_run:
            return

        config = self._load_runtime_config()
        if not config['auto_run_on_start']:
            self.context.log('info', 'EXP3 表情整理器已加载，auto_run_on_start=false，跳过自动执行。')
            return

        self._has_run = True
        self.context.log('info', 'EXP3 表情整理器开始执行，本次任务结束后会自动关闭插件。')

        try:
            summary = self._process_all_models(config)
            self._write_run_report(config, summary)

            totals = summary['totals']
            self.context.log(
                'info',
                'EXP3 表情整理完成：'
                f"模型目录 {totals['model_dirs']} 个，"
                f"跳过未变化模型 {totals['skipped_model_dirs']} 个，"
                f"更新 model3 {totals['updated_model_files']} 个，"
                f"更新表情 {totals['updated_expression_files']} 个，"
                f"警告 {totals['warnings']} 条。"
            )
        finally:
            if self._set_enabled_flag(False):
                self.context.log('info', 'EXP3 表情整理器已自动关闭。如需再次执行，请在前端重新启用并保存配置。')
            else:
                self.context.log('warn', 'EXP3 表情整理器执行结束，但自动回写 enabled=false 失败，请手动检查 plugin_config.json。')

    def _load_runtime_config(self):
        raw = self.context.get_plugin_config() or {}

        models_root_value = raw.get('models_root', '2D')
        models_root = Path(models_root_value)
        if not models_root.is_absolute():
            models_root = self.live2d_root / models_root

        backup_dir_value = raw.get('backup_dir', 'backups')
        backup_dir = Path(backup_dir_value)
        if not backup_dir.is_absolute():
            backup_dir = self.plugin_dir / backup_dir

        report_path_value = raw.get('report_path', 'last_run.md')
        report_path = Path(report_path_value)
        if not report_path.is_absolute():
            report_path = self.plugin_dir / report_path

        state_path_value = raw.get('state_file', 'processed_models.json')
        state_path = Path(state_path_value)
        if not state_path.is_absolute():
            state_path = self.plugin_dir / state_path

        policy = str(raw.get('overwrite_conflict_policy', 'rename')).strip().lower()
        if policy not in {'rename', 'skip', 'overwrite'}:
            policy = 'rename'

        return {
            'auto_run_on_start': normalize_bool(raw.get('auto_run_on_start', True), True),
            'models_root': models_root,
            'watermark_keyword': str(raw.get('watermark_keyword', '水印')).strip() or '水印',
            'expression_dir_names': {
                item.casefold() for item in normalize_csv(raw.get('expression_dir_names', 'expression,expressions'), ['expression', 'expressions'])
            },
            'append_first_expression_to_tail': normalize_bool(raw.get('append_first_expression_to_tail', True), True),
            'keep_watermark_expression': normalize_bool(raw.get('keep_watermark_expression', True), True),
            'create_backup': normalize_bool(raw.get('create_backup', True), True),
            'backup_dir': backup_dir,
            'overwrite_conflict_policy': policy,
            'report_path': report_path,
            'skip_processed_models': normalize_bool(raw.get('skip_processed_models', True), True),
            'state_path': state_path,
        }

    def _set_enabled_flag(self, enabled):
        config_path = self.plugin_dir / 'plugin_config.json'
        try:
            raw = {}
            if config_path.exists():
                raw = json.loads(config_path.read_text(encoding='utf-8-sig'))
                if not isinstance(raw, dict):
                    raw = {}

            raw['enabled'] = bool(enabled)
            config_path.write_text(
                json.dumps(raw, ensure_ascii=False, indent=2) + '\n',
                encoding='utf-8'
            )
            return True
        except Exception:
            return False

    def _process_all_models(self, config):
        started_at = datetime.now()
        self._backed_up_files = set()
        self._backup_root = None
        processing_state = self._load_processing_state(config)

        if config['create_backup']:
            self._backup_root = config['backup_dir'] / started_at.strftime('%Y%m%d_%H%M%S')

        summary = {
            'started_at': started_at.isoformat(timespec='seconds'),
            'finished_at': None,
            'models_root': str(config['models_root']),
            'backup_root': str(self._backup_root) if self._backup_root else None,
            'state_file': str(config['state_path']),
            'totals': {
                'model_dirs': 0,
                'skipped_model_dirs': 0,
                'model_files': 0,
                'expression_files': 0,
                'moved_files': 0,
                'renamed_files': 0,
                'deduplicated_files': 0,
                'updated_expression_files': 0,
                'updated_model_files': 0,
                'warnings': 0,
                'errors': 0,
            },
            'models': [],
        }

        models_root = config['models_root']
        if not models_root.exists():
            summary['finished_at'] = datetime.now().isoformat(timespec='seconds')
            summary['totals']['errors'] += 1
            summary['models'].append({
                'name': 'GLOBAL',
                'model_files': [],
                'expression_files': [],
                'watermark_files': [],
                'moved_files': [],
                'renamed_files': [],
                'deduplicated_files': [],
                'updated_expression_files': [],
                'updated_model_files': [],
                'warnings': [],
                'errors': [f'模型目录不存在: {models_root}'],
            })
            self.context.log('error', f'模型目录不存在，跳过处理: {models_root}')
            return summary

        model_dirs = sorted((item for item in models_root.iterdir() if item.is_dir()), key=lambda item: item.name.casefold())
        for model_dir in model_dirs:
            summary['totals']['model_dirs'] += 1
            model_key = self._model_state_key(model_dir, models_root)
            current_fingerprint = self._compute_model_fingerprint(model_dir)

            if self._should_skip_model(model_key, current_fingerprint, config, processing_state):
                model_files, expression_files = self._collect_model_inventory(model_dir, config)
                model_report = self._create_model_report(model_dir.name)
                model_report['model_files'] = [item.name for item in model_files]
                model_report['expression_files'] = [item.relative_to(model_dir).as_posix() for item in expression_files]
                model_report['skipped'] = True
                model_report['skip_reason'] = '目录指纹未变化，沿用已处理记录。'
                model_report['state_key'] = model_key
                summary['totals']['skipped_model_dirs'] += 1
                summary['totals']['model_files'] += len(model_files)
                summary['totals']['expression_files'] += len(expression_files)
                summary['models'].append(model_report)
                self.context.log('info', f'{model_dir.name}: 检测到目录未变化，已跳过。')
                self._touch_processing_state(processing_state, model_key, current_fingerprint)
                continue

            try:
                model_report = self._process_model_dir(model_dir, config, summary)
            except Exception as exc:
                model_report = self._create_model_report(model_dir.name)
                self._add_error(summary, model_report, f'{model_dir.name}: 处理过程中发生未捕获异常: {exc}')

            model_report['state_key'] = model_key
            final_fingerprint = self._compute_model_fingerprint(model_dir)
            self._update_processing_state(processing_state, model_key, final_fingerprint, model_report)
            summary['models'].append(model_report)

        self._save_processing_state(config, processing_state)

        summary['finished_at'] = datetime.now().isoformat(timespec='seconds')
        return summary

    def _process_model_dir(self, model_dir, config, summary):
        report = self._create_model_report(model_dir.name)

        expression_dirs = self._find_expression_dirs(model_dir, config)
        target_expression_dir = self._get_expression_target_dir(model_dir, config, expression_dirs)
        root_expression_files = sorted(
            [item for item in model_dir.iterdir() if is_expression_file(item)],
            key=lambda item: item.name.casefold()
        )

        if expression_dirs or root_expression_files or target_expression_dir.exists():
            target_expression_dir.mkdir(parents=True, exist_ok=True)

        for source_file in root_expression_files:
            self._relocate_expression_file(model_dir, source_file, target_expression_dir, config, summary, report)

        for expression_dir in sorted(expression_dirs, key=lambda item: item.name.casefold()):
            if expression_dir == target_expression_dir:
                continue
            self._flatten_expression_dir(model_dir, expression_dir, target_expression_dir, config, summary, report)

        model_files, expression_files = self._collect_model_inventory(model_dir, config)

        report['expression_files'] = [item.relative_to(model_dir).as_posix() for item in expression_files]
        report['model_files'] = [item.name for item in model_files]
        summary['totals']['expression_files'] += len(expression_files)
        summary['totals']['model_files'] += len(model_files)

        if not model_files:
            self._add_warning(summary, report, f'{model_dir.name}: 未找到 .model3.json 文件，跳过 Expressions 重建。')
            return report

        if not expression_files:
            self._add_warning(summary, report, f'{model_dir.name}: 未找到 .exp3.json 文件，跳过 Expressions 重建。')
            return report

        watermark_files = [
            item for item in expression_files
            if config['watermark_keyword'] in item.name
        ]
        report['watermark_files'] = [item.name for item in watermark_files]

        donor_parameters = []
        if watermark_files:
            donor_parameters = self._collect_watermark_parameters(watermark_files, summary, report)
            for expression_file in expression_files:
                if expression_file in watermark_files:
                    continue
                added_count = self._merge_watermark_parameters(expression_file, donor_parameters, config, summary, report)
                if added_count > 0:
                    report['updated_expression_files'].append({
                        'file': expression_file.name,
                        'added_parameters': added_count,
                    })
                    summary['totals']['updated_expression_files'] += 1

        expression_entries = self._build_expression_entries(model_dir, expression_files, watermark_files, config)
        if not expression_entries:
            self._add_warning(summary, report, f'{model_dir.name}: 未生成任何 Expressions 条目。')
            return report

        for model_file in model_files:
            if self._update_model_file(model_file, expression_entries, config, summary, report):
                report['updated_model_files'].append(model_file.name)
                summary['totals']['updated_model_files'] += 1

        return report

    def _create_model_report(self, name):
        return {
            'name': name,
            'model_files': [],
            'expression_files': [],
            'watermark_files': [],
            'moved_files': [],
            'renamed_files': [],
            'deduplicated_files': [],
            'updated_expression_files': [],
            'updated_model_files': [],
            'warnings': [],
            'errors': [],
            'skipped': False,
            'skip_reason': '',
            'state_key': None,
        }

    def _collect_root_inventory(self, model_dir):
        return self._collect_model_inventory(model_dir, {
            'expression_dir_names': {PREFERRED_EXPRESSION_DIR.casefold(), 'expression'}
        })

    def _collect_model_inventory(self, model_dir, config):
        model_files = sorted(
            [item for item in model_dir.iterdir() if is_model_file(item)],
            key=lambda item: item.name.casefold()
        )
        expression_dir = self._get_expression_target_dir(model_dir, config)
        if expression_dir.exists():
            expression_files = sorted(
                [item for item in expression_dir.iterdir() if is_expression_file(item)],
                key=lambda item: item.name.casefold()
            )
        else:
            expression_files = []
        return model_files, expression_files

    def _find_expression_dirs(self, model_dir, config):
        return sorted(
            [
                child for child in model_dir.iterdir()
                if child.is_dir() and child.name.casefold() in config['expression_dir_names']
            ],
            key=lambda item: (
                item.name.casefold() != PREFERRED_EXPRESSION_DIR.casefold(),
                item.name.casefold(),
                item.name,
            )
        )

    def _get_expression_target_dir(self, model_dir, config, expression_dirs=None):
        candidate_dirs = expression_dirs if expression_dirs is not None else self._find_expression_dirs(model_dir, config)
        if candidate_dirs:
            return candidate_dirs[0]
        return model_dir / PREFERRED_EXPRESSION_DIR

    def _load_processing_state(self, config):
        default_state = {
            'version': PROCESSING_STATE_VERSION,
            'plugin': 'exp3-model-processor',
            'updated_at': None,
            'models': {},
        }

        state_path = config['state_path']
        if not state_path.exists():
            return default_state

        try:
            data = json.loads(state_path.read_text(encoding='utf-8-sig'))
            if not isinstance(data, dict):
                return default_state
            if data.get('version') != PROCESSING_STATE_VERSION:
                self.context.log('info', '处理状态版本已更新，将重新扫描全部模型目录。')
                return default_state
            models = data.get('models')
            if not isinstance(models, dict):
                data['models'] = {}
            return {
                'version': data.get('version', PROCESSING_STATE_VERSION),
                'plugin': data.get('plugin', 'exp3-model-processor'),
                'updated_at': data.get('updated_at'),
                'models': data.get('models', {}),
            }
        except Exception as exc:
            self.context.log('warn', f'读取处理状态文件失败，已按首次执行处理: {exc}')
            return default_state

    def _save_processing_state(self, config, state):
        state_path = config['state_path']
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state['updated_at'] = datetime.now().isoformat(timespec='seconds')
        state_path.write_text(
            json.dumps(state, ensure_ascii=False, indent=2) + '\n',
            encoding='utf-8'
        )

    def _model_state_key(self, model_dir, models_root):
        return model_dir.relative_to(models_root).as_posix()

    def _compute_model_fingerprint(self, model_dir):
        hasher = hashlib.sha256()
        relevant_files = []

        for file_path in sorted(model_dir.rglob('*'), key=lambda item: item.relative_to(model_dir).as_posix().casefold()):
            if not file_path.is_file():
                continue
            if not is_expression_file(file_path) and not is_model_file(file_path):
                continue

            relative_path = file_path.relative_to(model_dir).as_posix()
            relevant_files.append(relative_path)
            hasher.update(relative_path.encode('utf-8'))
            hasher.update(b'\0')
            hasher.update(file_path.read_bytes())
            hasher.update(b'\0')

        if not relevant_files:
            return ''

        return hasher.hexdigest()

    def _should_skip_model(self, model_key, fingerprint, config, state):
        if not config['skip_processed_models']:
            return False

        record = state.get('models', {}).get(model_key)
        if not isinstance(record, dict):
            return False

        return record.get('status') == 'processed' and record.get('fingerprint') == fingerprint

    def _touch_processing_state(self, state, model_key, fingerprint):
        record = state.get('models', {}).get(model_key)
        if not isinstance(record, dict):
            return
        record['fingerprint'] = fingerprint
        record['last_seen_at'] = datetime.now().isoformat(timespec='seconds')

    def _update_processing_state(self, state, model_key, fingerprint, report):
        models = state.setdefault('models', {})
        now = datetime.now().isoformat(timespec='seconds')

        if report.get('skipped'):
            self._touch_processing_state(state, model_key, fingerprint)
            return

        if report['errors']:
            models[model_key] = {
                'status': 'failed',
                'fingerprint': fingerprint,
                'last_processed_at': now,
                'warnings': report['warnings'],
                'errors': report['errors'],
            }
            return

        models[model_key] = {
            'status': 'processed',
            'fingerprint': fingerprint,
            'last_processed_at': now,
            'model_files': report['model_files'],
            'expression_files': report['expression_files'],
            'warnings': report['warnings'],
        }

    def _flatten_expression_dir(self, model_dir, expression_dir, target_expression_dir, config, summary, report):
        expression_files = sorted(
            [item for item in expression_dir.iterdir() if is_expression_file(item)],
            key=lambda item: item.name.casefold()
        )

        for source_file in expression_files:
            self._relocate_expression_file(model_dir, source_file, target_expression_dir, config, summary, report)

    def _relocate_expression_file(self, model_dir, source_file, target_expression_dir, config, summary, report):
        target_file = target_expression_dir / source_file.name
        if source_file == target_file:
            return

        if not target_file.exists():
            self._backup_file(source_file, config)
            shutil.move(str(source_file), str(target_file))
            report['moved_files'].append({
                'from': str(source_file.relative_to(model_dir)),
                'to': str(target_file.relative_to(model_dir)),
            })
            summary['totals']['moved_files'] += 1
            return

        if self._file_hash(source_file) == self._file_hash(target_file):
            self._backup_file(source_file, config)
            source_file.unlink()
            report['deduplicated_files'].append({
                'removed': str(source_file.relative_to(model_dir)),
                'kept': str(target_file.relative_to(model_dir)),
            })
            summary['totals']['deduplicated_files'] += 1
            return

        policy = config['overwrite_conflict_policy']
        if policy == 'overwrite':
            self._backup_file(target_file, config)
            self._backup_file(source_file, config)
            target_file.unlink()
            shutil.move(str(source_file), str(target_file))
            report['moved_files'].append({
                'from': str(source_file.relative_to(model_dir)),
                'to': str(target_file.relative_to(model_dir)),
                'mode': 'overwrite',
            })
            summary['totals']['moved_files'] += 1
            return

        if policy == 'skip':
            self._add_warning(
                summary,
                report,
                f"{model_dir.name}: 同名表情冲突，已跳过 {source_file.relative_to(model_dir)}。"
            )
            return

        renamed_target = self._build_renamed_target(model_dir, target_expression_dir, source_file)
        self._backup_file(source_file, config)
        shutil.move(str(source_file), str(renamed_target))
        report['renamed_files'].append({
            'from': str(source_file.relative_to(model_dir)),
            'to': str(renamed_target.relative_to(model_dir)),
        })
        summary['totals']['renamed_files'] += 1

    def _collect_watermark_parameters(self, watermark_files, summary, report):
        donor_parameters = []
        seen = set()

        for watermark_file in watermark_files:
            data = self._read_json_file(watermark_file, summary, report)
            if not isinstance(data, dict):
                continue
            parameters = data.get('Parameters', [])
            if not isinstance(parameters, list):
                self._add_warning(summary, report, f'{watermark_file.name}: Parameters 不是数组，已跳过。')
                continue

            for parameter in parameters:
                key = stable_json(parameter)
                if key in seen:
                    continue
                seen.add(key)
                donor_parameters.append(copy.deepcopy(parameter))

        return donor_parameters

    def _merge_watermark_parameters(self, expression_file, donor_parameters, config, summary, report):
        if not donor_parameters:
            return 0

        data = self._read_json_file(expression_file, summary, report)
        if not isinstance(data, dict):
            return 0

        parameters = data.get('Parameters')
        if parameters is None:
            parameters = []
        if not isinstance(parameters, list):
            self._add_warning(summary, report, f'{expression_file.name}: Parameters 不是数组，已跳过水印合并。')
            return 0

        existing = {stable_json(parameter) for parameter in parameters}
        appended = []
        for donor_parameter in donor_parameters:
            key = stable_json(donor_parameter)
            if key in existing:
                continue
            parameters.append(copy.deepcopy(donor_parameter))
            existing.add(key)
            appended.append(donor_parameter)

        if not appended:
            return 0

        data['Parameters'] = parameters
        self._write_json_file(expression_file, data, config)
        return len(appended)

    def _build_expression_entries(self, model_dir, expression_files, watermark_files, config):
        watermark_names = {item.name for item in watermark_files}
        entries = []

        for expression_file in expression_files:
            if not config['keep_watermark_expression'] and expression_file.name in watermark_names:
                continue
            entries.append({
                'Name': strip_expression_suffix(expression_file.name),
                'File': expression_file.relative_to(model_dir).as_posix(),
            })

        if entries and config['append_first_expression_to_tail']:
            entries.append(dict(entries[0]))

        return entries

    def _update_model_file(self, model_file, expression_entries, config, summary, report):
        original_text = self._read_text(model_file)
        try:
            model_data = json.loads(original_text)
        except json.JSONDecodeError as exc:
            self._add_error(summary, report, f'{model_file.name}: JSON 解析失败: {exc}')
            return False

        file_references = model_data.get('FileReferences')
        if not isinstance(file_references, dict):
            self._add_warning(summary, report, f'{model_file.name}: 缺少 FileReferences，已跳过。')
            return False

        rebuilt_file_references = {}
        inserted = False
        for key, value in file_references.items():
            if key == 'Expressions':
                continue
            rebuilt_file_references[key] = value
            if key == 'DisplayInfo':
                rebuilt_file_references['Expressions'] = copy.deepcopy(expression_entries)
                inserted = True

        if not inserted:
            rebuilt_file_references['Expressions'] = copy.deepcopy(expression_entries)
            self._add_warning(summary, report, f'{model_file.name}: 未找到 DisplayInfo，已将 Expressions 追加到 FileReferences 末尾。')

        model_data['FileReferences'] = rebuilt_file_references
        new_text = json.dumps(model_data, ensure_ascii=False, indent=2) + '\n'
        if new_text == original_text:
            return False

        self._backup_file(model_file, config)
        model_file.write_text(new_text, encoding='utf-8')
        return True

    def _write_json_file(self, file_path, data, config):
        self._backup_file(file_path, config)
        file_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

    def _read_json_file(self, file_path, summary, report):
        text = self._read_text(file_path)
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            self._add_error(summary, report, f'{file_path.name}: JSON 解析失败: {exc}')
            return None

    def _read_text(self, file_path):
        return file_path.read_text(encoding='utf-8-sig')

    def _backup_file(self, file_path, config):
        if not config['create_backup'] or not self._backup_root or not file_path.exists():
            return

        try:
            relative_path = file_path.relative_to(self.live2d_root)
        except ValueError:
            relative_path = Path(file_path.name)

        backup_path = self._backup_root / relative_path
        backup_key = str(backup_path)
        if backup_key in self._backed_up_files:
            return

        backup_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(file_path), str(backup_path))
        self._backed_up_files.add(backup_key)

    def _build_renamed_target(self, model_dir, target_expression_dir, source_file):
        base_name = strip_expression_suffix(source_file.name)
        source_tag = 'root' if source_file.parent == model_dir else (source_file.parent.name or PREFERRED_EXPRESSION_DIR)
        candidate = target_expression_dir / f'{base_name}__{source_tag}{EXPRESSION_SUFFIX}'
        counter = 2
        while candidate.exists():
            candidate = target_expression_dir / f'{base_name}__{source_tag}_{counter}{EXPRESSION_SUFFIX}'
            counter += 1
        return candidate

    def _file_hash(self, file_path):
        return hashlib.sha256(file_path.read_bytes()).hexdigest()

    def _write_run_report(self, config, summary):
        report_path = config['report_path']
        report_path.parent.mkdir(parents=True, exist_ok=True)

        lines = [
            '# EXP3 表情整理运行报告',
            '',
            f"- 开始时间: {summary['started_at']}",
            f"- 结束时间: {summary['finished_at']}",
            f"- 模型目录: {summary['models_root']}",
            f"- 备份目录: {summary['backup_root'] or '未启用'}",
            f"- 状态文件: {summary['state_file']}",
            '',
            '## 汇总',
            '',
        ]

        totals = summary['totals']
        for label, key in [
            ('模型目录', 'model_dirs'),
            ('跳过未变化模型', 'skipped_model_dirs'),
            ('model3 文件', 'model_files'),
            ('exp3 文件', 'expression_files'),
            ('移动文件', 'moved_files'),
            ('重命名文件', 'renamed_files'),
            ('去重删除文件', 'deduplicated_files'),
            ('更新表情文件', 'updated_expression_files'),
            ('更新 model3 文件', 'updated_model_files'),
            ('警告', 'warnings'),
            ('错误', 'errors'),
        ]:
            lines.append(f'- {label}: {totals[key]}')

        for model in summary['models']:
            lines.extend([
                '',
                f"## {model['name']}",
                '',
                f"- 状态键: {model['state_key'] or model['name']}",
                f"- 是否跳过: {'是' if model.get('skipped') else '否'}",
                f"- model3 文件: {', '.join(model['model_files']) if model['model_files'] else '无'}",
                f"- exp3 文件: {', '.join(model['expression_files']) if model['expression_files'] else '无'}",
                f"- 水印文件: {', '.join(model['watermark_files']) if model['watermark_files'] else '无'}",
            ])

            if model.get('skipped') and model.get('skip_reason'):
                lines.append(f"- 跳过原因: {model['skip_reason']}")

            if model['moved_files']:
                lines.append('- 移动文件:')
                for item in model['moved_files']:
                    mode = f" ({item['mode']})" if 'mode' in item else ''
                    lines.append(f"  - {item['from']} -> {item['to']}{mode}")

            if model['renamed_files']:
                lines.append('- 重命名文件:')
                for item in model['renamed_files']:
                    lines.append(f"  - {item['from']} -> {item['to']}")

            if model['deduplicated_files']:
                lines.append('- 去重删除文件:')
                for item in model['deduplicated_files']:
                    lines.append(f"  - 删除 {item['removed']}，保留 {item['kept']}")

            if model['updated_expression_files']:
                lines.append('- 已更新表情文件:')
                for item in model['updated_expression_files']:
                    lines.append(f"  - {item['file']}，追加参数 {item['added_parameters']} 条")

            if model['updated_model_files']:
                lines.append(f"- 已更新 model3: {', '.join(model['updated_model_files'])}")

            if model['warnings']:
                lines.append('- 警告:')
                for item in model['warnings']:
                    lines.append(f'  - {item}')

            if model['errors']:
                lines.append('- 错误:')
                for item in model['errors']:
                    lines.append(f'  - {item}')

        report_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')

    def _add_warning(self, summary, report, message):
        report['warnings'].append(message)
        summary['totals']['warnings'] += 1
        self.context.log('warn', message)

    def _add_error(self, summary, report, message):
        report['errors'].append(message)
        summary['totals']['errors'] += 1
        self.context.log('error', message)


if __name__ == '__main__':
    run(Exp3ModelProcessorPlugin)