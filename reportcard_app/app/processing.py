import json
import os
import re

import pandas as pd

from app import app, db
from app.models import Session, Skater


# --- Helper Functions ---

def smart_capitalize(s):
    """Capitalizes the first letter of a string without affecting the rest."""
    if not s:
        return ""
    return s[0].upper() + s[1:]


def normalize_name(name):
    """
    Capitalizes and normalizes a skater's name for case-insensitive matching
    across Uplifter exports.
    """
    if not isinstance(name, str):
        return "", ""

    def capitalize_hyphenated(part):
        return '-'.join([smart_capitalize(sub) for sub in part.split('-')])

    capitalized_name = ' '.join([capitalize_hyphenated(word) for word in name.split()])
    normalized = capitalized_name.lower().strip()
    normalized = re.sub(r'\s+', ' ', normalized)
    normalized = re.sub(r'[^a-z0-9\s-]', '', normalized)

    return capitalized_name, normalized


def load_mapping_df(filename):
    """Loads a mapping CSV from the data/mapping directory."""
    path = os.path.join(app.root_path, '..', 'data', 'mapping', filename)
    return pd.read_csv(path)


def transform_ribbon_name(ribbon):
    """Standardizes Uplifter ribbon headers to match skill_names.csv and ribbons.csv."""
    if not isinstance(ribbon, str):
        return ""

    cleaned = ribbon.strip()

    if re.match(r'^pre-?canskate$', cleaned, re.IGNORECASE):
        return "PreCanSkate"

    cs_match = re.match(r'^CanSkate\s+(\d+)\s*-\s*(Agility|Balance|Control)$', cleaned, re.IGNORECASE)
    if cs_match:
        return f"{cs_match.group(2).title()} {cs_match.group(1)}"

    return cleaned


def clean_skill_name(skill):
    """Strips multi-line descriptions from Speed Drills and trims whitespace."""
    if not isinstance(skill, str):
        return ""
    cleaned = skill.strip()
    cleaned = re.sub(r'^(Speed Drill #\d+):.*$', r'\1', cleaned, flags=re.DOTALL)
    return cleaned


def normalize_achievement_columns(df):
    """
    Renames Beaumont Uplifter achievement columns to unified keys:
    - PreCanSkate
    - Agility 1..6, Balance 1..6, Control 1..6
    - Stage 1..6
    """
    rename_map = {}
    for col in df.columns:
        c = str(col).strip()
        c_compact = re.sub(r'[\s\-:_]+', '', c.lower())

        if 'precanskate' in c_compact:
            rename_map[col] = 'PreCanSkate'
            continue

        rib_match = re.match(r'^CanSkate\s+(\d+)\s*-\s*(Agility|Balance|Control)$', c, re.IGNORECASE)
        if rib_match:
            rename_map[col] = f"{rib_match.group(2).title()} {rib_match.group(1)}"
            continue

        stage_match = re.search(r'(?:CanSkate|Stage)\s*(\d+)$', c, re.IGNORECASE)
        if stage_match and ('learn to skate' in c.lower() or 'stage' in c.lower()):
            rename_map[col] = f"Stage {stage_match.group(1)}"
            continue

    df = df.rename(columns=rename_map)

    # Normalize all date cells in achievement columns to YYYY-MM-DD strings
    ach_cols = [c for c in df.columns if c == 'PreCanSkate'
                or re.match(r'^(Agility|Balance|Control|Stage)\s+[1-6]$', str(c))]
    for col in ach_cols:
        parsed = pd.to_datetime(df[col], errors='coerce')
        df[col] = parsed.dt.strftime('%Y-%m-%d').where(parsed.notna(), None)

    return df


# --- Contacts Parsing & Import ---

def parse_contacts_file(file_path):
    """
    Parses an Uplifter 'Programs - Registered Skaters' Excel or CSV export.
    Returns (contacts_dict, error_message) where contacts_dict maps
    normalized_name -> {'parent_name': str, 'parent_email': str}.
    """
    try:
        if file_path.lower().endswith('.csv'):
            df = pd.read_csv(file_path)
        else:
            df = pd.read_excel(file_path)
    except Exception as e:
        return None, f"Could not read contacts file: {e}"

    col_lookup = {str(c).strip().lower(): c for c in df.columns}

    first_col = col_lookup.get('skater first name') or col_lookup.get('first name')
    last_col = col_lookup.get('skater last name') or col_lookup.get('last name')
    email_col = col_lookup.get('account owner email address') or col_lookup.get('email address') or col_lookup.get('email')
    reg_email_col = col_lookup.get('registering member email address')
    parent_col = col_lookup.get('account owner contact name') or col_lookup.get('contact name')

    if not first_col or not last_col or not email_col:
        return None, (
            "Contacts file must contain 'Skater First Name', 'Skater Last Name', "
            "and 'Account Owner Email Address' columns."
        )

    contacts = {}
    for _, row in df.iterrows():
        first = str(row.get(first_col, '')).strip() if pd.notna(row.get(first_col)) else ''
        last = str(row.get(last_col, '')).strip() if pd.notna(row.get(last_col)) else ''
        if not first and not last:
            continue

        _, norm_name = normalize_name(f"{first} {last}")
        if not norm_name:
            continue

        emails = []
        primary_email = str(row.get(email_col, '')).strip() if pd.notna(row.get(email_col)) else ''
        if primary_email and '@' in primary_email:
            emails.append(primary_email.lower())

        if reg_email_col:
            sec_email = str(row.get(reg_email_col, '')).strip() if pd.notna(row.get(reg_email_col)) else ''
            if sec_email and '@' in sec_email and sec_email.lower() not in emails:
                emails.append(sec_email.lower())

        parent_name = str(row.get(parent_col, '')).strip() if (parent_col and pd.notna(row.get(parent_col))) else ''

        if emails:
            contacts[norm_name] = {
                'parent_name': parent_name,
                'parent_email': ', '.join(emails),
            }

    return contacts, None


def import_contacts_for_session(session_id, file_path):
    """
    Matches a Contacts export against skaters in an existing session and
    updates their parent_name and parent_email fields.
    """
    contacts, error = parse_contacts_file(file_path)
    if error:
        return False, error, 0, 0

    skaters = Skater.query.filter_by(session_id=session_id).all()
    matched = 0
    for skater in skaters:
        info = contacts.get(skater.normalized_name)
        if info:
            skater.parent_name = info['parent_name'] or skater.parent_name
            skater.parent_email = info['parent_email']
            matched += 1

    db.session.commit()
    return True, None, matched, len(skaters)


# --- Report Identification and Initial Loading ---

def identify_report_type(file_path):
    """Identifies the report type by inspecting the first worksheet."""
    try:
        df = pd.read_excel(file_path, header=None, sheet_name=0, nrows=5)
        first_row_values = [str(v).strip().lower() for v in df.iloc[0].values]
        if 'first name' in first_row_values and 'last name' in first_row_values:
            return 'Achievements'
        if any(isinstance(cell, str) and 'coaches:' in cell.lower() for cell in df.iloc[1].values):
            return 'Evaluations'
        return 'Unknown'
    except Exception as e:
        app.logger.error(f"Could not read or identify report type for {file_path}: {e}")
        return 'Unknown'


def get_session_name_from_evaluations(file_path):
    """Extracts the session title from cell A1 of the Evaluations report."""
    try:
        df = pd.read_excel(file_path, header=None, sheet_name=0, nrows=1)
        return str(df.iloc[0, 0]).strip()
    except Exception:
        return None


def get_skater_list_from_evaluations(file_path):
    """Loads unique skater names from the Evaluations report for upload validation."""
    xls = pd.ExcelFile(file_path)
    all_skaters = set()
    for sheet_name in xls.sheet_names:
        if any(keyword in sheet_name.lower() for keyword in ['canskate', 'pre-canskate']):
            skater_col = pd.read_excel(
                xls, sheet_name=sheet_name, header=None, usecols=[0], skiprows=3
            ).squeeze("columns")
            cleaned_skaters = skater_col.dropna().astype(str).str.strip()
            all_skaters.update(cleaned_skaters)

    all_skaters = {name for name in all_skaters if name and not name.startswith('*')}
    eval_df = pd.DataFrame(list(all_skaters), columns=['Skater Name'])
    if not eval_df.empty:
        _, eval_df['Normalized Name'] = zip(*eval_df['Skater Name'].apply(normalize_name))
    else:
        eval_df['Normalized Name'] = []
    return eval_df


# --- Data Validation and Confirmation Page Logic ---

def are_sessions_compatible(form_name, eval_name):
    """Performs a flexible comparison of session names."""
    if not form_name or not eval_name:
        return False
    form_processed = re.sub(r'([a-zA-Z])([0-9])', r'\1 \2', form_name)
    eval_processed = re.sub(r'([a-zA-Z])([0-9])', r'\1 \2', eval_name)
    norm_form = set(re.findall(r'\w+', form_processed.lower()))
    norm_eval = set(re.findall(r'\w+', eval_processed.lower()))
    if 'cs' in norm_form:
        norm_form.discard('cs')
        norm_form.add('canskate')
    intersection = norm_form.intersection(norm_eval)
    match_score = (len(intersection) / len(norm_form)) if len(norm_form) > 0 else 0
    return match_score > 0.5


def validate_and_load_data(session_path, form_session_name):
    """Validates uploaded Excel files and returns summary data for the confirmation page."""
    file1_path = os.path.join(session_path, 'upload1.xlsx')
    file2_path = os.path.join(session_path, 'upload2.xlsx')
    file1_type = identify_report_type(file1_path)
    file2_type = identify_report_type(file2_path)

    if {file1_type, file2_type} != {'Achievements', 'Evaluations'}:
        return {
            'success': False,
            'message': "Upload failed. Please ensure you upload one Achievements and one Evaluations report."
        }

    achievements_path = file1_path if file1_type == 'Achievements' else file2_path
    evaluations_path = file2_path if file1_type == 'Achievements' else file1_path

    eval_session_name = get_session_name_from_evaluations(evaluations_path)

    if not are_sessions_compatible(form_session_name, eval_session_name):
        msg = f"Session name mismatch. Form said '{form_session_name}', but file seems to be for '{eval_session_name}'."
        return {'success': False, 'message': msg}

    try:
        achievements_df = pd.read_excel(achievements_path)
        achievements_df['Skater Name_temp'] = (
            achievements_df['First Name'].astype(str).str.strip() + ' ' +
            achievements_df['Last Name'].astype(str).str.strip()
        )
        _, achievements_df['Normalized Name'] = zip(*achievements_df['Skater Name_temp'].apply(normalize_name))

        evaluations_df = get_skater_list_from_evaluations(evaluations_path)

        date_cols = achievements_df.drop(
            columns=['First Name', 'Last Name', 'Skater Name_temp', 'Normalized Name'],
            errors='ignore'
        )
        latest_date = pd.to_datetime(date_cols.stack(), errors='coerce').max()
        latest_achievement_date = latest_date.strftime('%Y-%m-%d') if pd.notna(latest_date) else 'N/A'

        ach_skaters_normalized = set(achievements_df['Normalized Name'])
        eval_skaters_normalized = set(evaluations_df['Normalized Name'])

        common_skaters = ach_skaters_normalized.intersection(eval_skaters_normalized)
        denominator = max(len(ach_skaters_normalized), len(eval_skaters_normalized))
        match_percentage = (len(common_skaters) / denominator * 100) if denominator > 0 else 0

        if match_percentage < 80:
            msg = f"Low skater match between files ({match_percentage:.0f}%). Please check if they are for the same session."
            return {'success': False, 'message': msg}

        # Optional contacts file validation
        contacts_matched = None
        for fname in ('contacts.xlsx', 'contacts.csv'):
            cpath = os.path.join(session_path, fname)
            if os.path.exists(cpath):
                contacts_map, c_err = parse_contacts_file(cpath)
                if c_err:
                    return {'success': False, 'message': c_err}
                contacts_matched = len(eval_skaters_normalized.intersection(set(contacts_map.keys())))
                break

        return {
            'success': True,
            'form_session_name': form_session_name,
            'eval_session_name': eval_session_name,
            'skater_count': len(evaluations_df),
            'latest_achievement_date': latest_achievement_date,
            'skater_match_percentage': f"{match_percentage:.0f}%",
            'contacts_matched': contacts_matched,
            'session_path': session_path
        }
    except Exception as e:
        app.logger.error(f"Error during data processing: {e}", exc_info=True)
        return {'success': False, 'message': 'An error occurred while processing the Excel files.'}


# --- Core Data Processing and Database Saving ---

def process_and_save_to_db(session_path, session_name, club_name, report_date, replace=False):
    """Processes the validated files and saves the session and skater records to SQLite."""
    existing_session = Session.query.filter_by(name=session_name).first()
    if existing_session:
        if replace:
            db.session.delete(existing_session)
            db.session.commit()
        else:
            return False, None

    upload1_path = os.path.join(session_path, 'upload1.xlsx')
    upload2_path = os.path.join(session_path, 'upload2.xlsx')

    achievements_path = upload1_path if identify_report_type(upload1_path) == 'Achievements' else upload2_path
    evaluations_path = upload2_path if identify_report_type(upload1_path) == 'Achievements' else upload1_path

    # Load optional contacts map if uploaded
    contacts_map = {}
    for fname in ('contacts.xlsx', 'contacts.csv'):
        cpath = os.path.join(session_path, fname)
        if os.path.exists(cpath):
            parsed, _ = parse_contacts_file(cpath)
            if parsed:
                contacts_map = parsed
            break

    try:
        achievements_df = pd.read_excel(achievements_path)
        achievements_df['Skater Name_temp'] = (
            achievements_df['First Name'].astype(str).str.strip() + ' ' +
            achievements_df['Last Name'].astype(str).str.strip()
        )
        achievements_df['Skater Name'], achievements_df['Normalized Name'] = zip(
            *achievements_df['Skater Name_temp'].apply(normalize_name)
        )
        achievements_df = achievements_df.drop(columns=['First Name', 'Last Name', 'Skater Name_temp'])
        achievements_df = normalize_achievement_columns(achievements_df)

        evals_df = load_and_transform_evaluations(evaluations_path)
        merged_df = pd.merge(evals_df, achievements_df, on='Normalized Name', how='left', suffixes=('', '_ach'))

        merged_df['Skater Name'] = merged_df['Skater Name'].fillna(merged_df['Skater Name_ach'])
        merged_df = merged_df.drop(columns=['Skater Name_ach'], errors='ignore')

        merged_df = autofix_achievement_dates(merged_df)
        merged_df = generate_badge_dates(merged_df)
        validation_results = validate_missing_ribbons(merged_df, report_date)

        new_session = Session(
            name=session_name,
            club_name=club_name,
            report_date=report_date,
            validation_results=json.dumps(validation_results)
        )
        db.session.add(new_session)
        db.session.commit()

        for _, row in merged_df.iterrows():
            skater_data_dict = row.to_dict()
            final_data = {k: v for k, v in skater_data_dict.items() if pd.notna(v)}
            norm_name = final_data.get('Normalized Name')
            contact_info = contacts_map.get(norm_name, {})

            skater = Skater(
                name=final_data.get('Skater Name'),
                normalized_name=norm_name,
                group_name=final_data.get('Group Name'),
                parent_name=contact_info.get('parent_name'),
                parent_email=contact_info.get('parent_email'),
                session_id=new_session.id,
                skater_data=json.dumps(final_data, default=str)
            )
            db.session.add(skater)

        db.session.commit()
        return True, new_session.id

    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error during database import: {e}", exc_info=True)
        return False, None


def load_and_transform_evaluations(file_path):
    """
    Loads and consolidates all evaluation tabs into one row per skater,
    keeping human-readable skill names ('Our Name') for validation and PDF mapping.
    """
    xls = pd.ExcelFile(file_path)
    all_skater_data = []
    group_pattern = re.compile(r'--\s*(.*)')

    for sheet_name in xls.sheet_names:
        if not any(kw in sheet_name.lower() for kw in ['canskate', 'pre-canskate']):
            continue

        match = group_pattern.search(sheet_name)
        group_name = match.group(1).strip() if match else 'Unknown Group'

        header_df = pd.read_excel(xls, sheet_name=sheet_name, header=None, nrows=3)
        ribbon_names_raw = header_df.iloc[1, 1:].ffill()
        skill_names_raw = header_df.iloc[2, 1:]

        raw_column_names = [
            f"{transform_ribbon_name(ribbon)} - {clean_skill_name(skill)}"
            for ribbon, skill in zip(ribbon_names_raw, skill_names_raw)
        ]

        sheet_df = pd.read_excel(xls, sheet_name=sheet_name, header=None, skiprows=3)
        sheet_df.columns = ['Skater Name'] + raw_column_names

        sheet_df = sheet_df.dropna(subset=['Skater Name'])
        sheet_df['Skater Name'] = sheet_df['Skater Name'].astype(str).str.strip()
        sheet_df = sheet_df[~sheet_df['Skater Name'].str.startswith('*')]

        if sheet_df.empty:
            continue

        sheet_df['Skater Name'], sheet_df['Normalized Name'] = zip(*sheet_df['Skater Name'].apply(normalize_name))
        sheet_df['Group Name'] = group_name

        for col in raw_column_names:
            sheet_df[col] = sheet_df[col].astype(str).str.contains('✓', na=False)

        all_skater_data.append(sheet_df)

    if not all_skater_data:
        return pd.DataFrame()

    combined_df = pd.concat(all_skater_data, ignore_index=True)

    id_cols = ['Skater Name', 'Group Name', 'Normalized Name']
    skill_cols = [col for col in combined_df.columns if col not in id_cols]

    for col in skill_cols:
        combined_df[col] = combined_df[col].fillna(False).astype(bool)

    agg_dict = {col: 'any' for col in skill_cols}
    agg_dict.update({
        'Skater Name': 'first',
        'Group Name': lambda s: ', '.join(sorted(set(s.dropna().astype(str))))
    })

    final_df = combined_df.groupby('Normalized Name', as_index=False).agg(agg_dict)
    return process_skill_variations(final_df)


def process_skill_variations(df):
    """Consolidates multi-variation skills (e.g., CW/CCW or R/L) using skill_names.csv."""
    skill_map_df = load_mapping_df('skill_names.csv')
    final_df = df.copy()
    cols_to_drop = []

    for mapped_skill, group in skill_map_df.groupby('Mapped Skill Name'):
        original_skills = group['Skill Names'].astype(str).str.strip().tolist()
        existing_skills = [s for s in original_skills if s in final_df.columns]

        if not existing_skills:
            continue

        if len(existing_skills) == 1 and existing_skills[0] == mapped_skill:
            continue

        try:
            var_str = str(group['Variations Required'].iloc[0]).strip()
            variations_needed = int(var_str.split(' of ')[0])
            final_df[mapped_skill] = final_df[existing_skills].sum(axis=1) >= variations_needed
            cols_to_drop.extend([s for s in existing_skills if s != mapped_skill])
        except (ValueError, IndexError):
            app.logger.warning(f"Could not parse Variations Required for '{mapped_skill}': {group['Variations Required'].iloc[0]}")
            continue

    final_df.drop(columns=cols_to_drop, inplace=True, errors='ignore')
    return final_df


# --- Validation and Autofix Functions ---

def autofix_achievement_dates(df):
    """Ensures no earlier stage ribbon date is chronologically later than a higher stage date."""
    for index, skater in df.iterrows():
        for category in ['Agility', 'Balance', 'Control']:
            dates = {}
            for stage in range(1, 7):
                col_name = f"{category} {stage}"
                if col_name in df.columns and pd.notna(skater.get(col_name)):
                    parsed = pd.to_datetime(skater[col_name], errors='coerce')
                    if pd.notna(parsed):
                        dates[stage] = parsed

            for stage in range(6, 1, -1):
                if stage in dates and (stage - 1) in dates:
                    if dates[stage - 1] > dates[stage]:
                        dates[stage - 1] = dates[stage]
                        df.loc[index, f"{category} {stage - 1}"] = dates[stage].strftime('%Y-%m-%d')
    return df


def generate_badge_dates(df):
    """Populates Stage 1-6 badge dates whenever all three ribbons for that stage are present."""
    for stage in range(1, 7):
        badge_col = f"Stage {stage}"
        ribbon_cols = [f"Agility {stage}", f"Balance {stage}", f"Control {stage}"]

        if all(col in df.columns for col in ribbon_cols):
            if badge_col not in df.columns:
                df[badge_col] = None

            for index, skater in df.iterrows():
                if all(pd.notna(skater.get(c)) for c in ribbon_cols):
                    parsed_dates = [pd.to_datetime(skater[c], errors='coerce') for c in ribbon_cols]
                    valid_dates = [d for d in parsed_dates if pd.notna(d)]
                    if valid_dates:
                        df.loc[index, badge_col] = max(valid_dates).strftime('%Y-%m-%d')
    return df


def validate_missing_ribbons(df, report_date):
    """Flags skaters who passed enough skills for a ribbon but have no achievement date recorded."""
    ribbon_reqs = load_mapping_df('ribbons.csv')
    missing_ribbons = []

    for _, req in ribbon_reqs.iterrows():
        ribbon_name = str(req['Ribbon']).strip()
        elements_needed = int(req['Skills Required'])

        elements_for_ribbon = [
            col for col in df.columns
            if isinstance(col, str) and col.startswith(f"{ribbon_name} - ")
        ]
        if not elements_for_ribbon:
            continue

        passed_counts = df[elements_for_ribbon].fillna(False).astype(bool).sum(axis=1)
        earned_mask = passed_counts >= elements_needed

        for idx, skater in df[earned_mask].iterrows():
            has_ribbon_date = (ribbon_name in df.columns) and pd.notna(skater.get(ribbon_name))
            if not has_ribbon_date:
                suggested_date = report_date

                parts = ribbon_name.split(' ')
                if len(parts) == 2 and parts[1].isdigit():
                    category, stage = parts[0], int(parts[1])
                    for next_stage in range(stage + 1, 7):
                        next_col = f"{category} {next_stage}"
                        if next_col in df.columns and pd.notna(skater.get(next_col)):
                            suggested_date = skater[next_col]
                            break

                missing_ribbons.append({
                    'Skater Name': skater['Skater Name'],
                    'Ribbon': ribbon_name,
                    'Skills Passed': int(passed_counts.loc[idx]),
                    'Skills Required': elements_needed,
                    'Suggested Date': pd.to_datetime(suggested_date).strftime('%Y-%m-%d')
                })

    return missing_ribbons


def rerun_validation(session_id):
    """Re-runs date autofix, badge calculation, and missing-ribbon validation, persisting updates."""
    session_obj = Session.query.get(session_id)
    if not session_obj or not session_obj.skaters:
        return

    skaters = session_obj.skaters
    skater_data_list = [json.loads(s.skater_data) for s in skaters]
    df = pd.DataFrame(skater_data_list)

    df = autofix_achievement_dates(df)
    df = generate_badge_dates(df)
    validation_results = validate_missing_ribbons(df, session_obj.report_date)

    for skater, (_, row) in zip(skaters, df.iterrows()):
        cleaned_row = {k: v for k, v in row.to_dict().items() if pd.notna(v)}
        skater.skater_data = json.dumps(cleaned_row, default=str)

    session_obj.validation_results = json.dumps(validation_results)
    db.session.commit()
