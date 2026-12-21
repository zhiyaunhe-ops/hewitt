"""Project labels are independent of staged project plans and task execution state."""
import time


SCHEMA = '''
CREATE TABLE IF NOT EXISTS task_classification (
    task_id TEXT PRIMARY KEY REFERENCES tasks(id),
    project_tag TEXT, for_fun INTEGER NOT NULL DEFAULT 0,
    updated REAL NOT NULL);
'''


class ClassificationMixin:
    @staticmethod
    def _classification_values(project_tag=None, for_fun=False):
        if type(for_fun) is not bool:
            raise ValueError('for_fun must be a boolean')
        if project_tag is not None and not isinstance(project_tag, str):
            raise ValueError('project_tag must be text or omitted')
        project_tag = project_tag.strip() if project_tag is not None else ''
        if len(project_tag) > 80 or any(ord(char) < 32 for char in project_tag):
            raise ValueError('project_tag must be at most 80 characters without control characters')
        if project_tag and for_fun:
            raise ValueError('Choose a project or for_fun, not both')
        return {'project_tag': project_tag or None, 'for_fun': for_fun}

    @staticmethod
    def _classification(con, task_id):
        row = con.execute('SELECT project_tag,for_fun FROM task_classification WHERE task_id=?', (task_id,)).fetchone()
        return {'project_tag': row['project_tag'] if row else None, 'for_fun': bool(row['for_fun']) if row else False}

    @staticmethod
    def _write_classification(con, task_id, values):
        con.execute('''INSERT INTO task_classification VALUES(?,?,?,?) ON CONFLICT(task_id)
            DO UPDATE SET project_tag=excluded.project_tag,for_fun=excluded.for_fun,updated=excluded.updated''',
                    (task_id, values['project_tag'], int(values['for_fun']), time.time()))

    def task_classify(self, task_id, project_tag=None, for_fun=False):
        """Set a project label or explicitly mark a task as non-project work for fun."""
        values = self._classification_values(project_tag, for_fun)
        with self.tx() as con:
            self.row(con, 'tasks', task_id)
            previous = self._classification(con, task_id)
            if previous != values:
                self._write_classification(con, task_id, values)
                self.event(con, task_id, None, 'classified', {'previous': previous, **values})
        return self.get_task(task_id)


ACTIONS = {
    'task_classify': ('Set a project label, or mark non-project work for fun; omit both to clear.',
                      {'task_id': 'string', 'project_tag': 'string', 'for_fun': 'boolean'}, ['task_id']),
}
