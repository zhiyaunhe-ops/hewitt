"""Effective project ownership for local views, without classifying delivery plans for publication."""


def delivery_plan_parents(con, plan_id=None):
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dsh_item_plans'").fetchone():
        return {}

    rows = con.execute('''SELECT link.plan_id, item.id, item.key, item.task_id,
                                classification.project_tag, classification.for_fun
                         FROM dsh_item_plans link
                         JOIN items item ON item.id=link.item_id
                         LEFT JOIN task_classification classification ON classification.task_id=item.task_id
                         WHERE ? IS NULL OR link.plan_id=?''', (plan_id, plan_id))
    return {ident: {'project_tag': tag, 'for_fun': bool(for_fun),
                    'delivery': {'id': item_id, 'key': key, 'task_id': parent_id}}
            for ident, item_id, key, parent_id, tag, for_fun in rows}
