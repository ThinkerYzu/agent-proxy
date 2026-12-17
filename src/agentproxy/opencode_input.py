"""Convert native OpenCode question forms to agent-proxy choices."""

from __future__ import annotations


def form_questions(form):
    fields = form.get("fields")
    if not isinstance(fields, list) or not fields:
        raise ValueError("expected OpenCode question fields")
    questions = []
    native_fields = {}
    for field in fields:
        if not isinstance(field, dict):
            raise ValueError("invalid OpenCode question field")
        key = field.get("key")
        multiple = field.get("type") == "multiselect"
        if not isinstance(key, str) or field.get("type") not in ("string", "select", "multiselect"):
            raise ValueError("unsupported OpenCode question field")
        options = {}
        descriptions = []
        for choice in field.get("options") or []:
            label, value = choice.get("label"), choice.get("value")
            if not isinstance(label, str) or not isinstance(value, str) or label in options:
                raise ValueError("invalid OpenCode choice")
            options[label] = value
            descriptions.append({"label": label, "description": choice.get("description", "")})
        if multiple and not options:
            raise ValueError("OpenCode multiselect needs choices")
        questions.append({
            "id": key,
            "header": field.get("title", ""),
            "question": field.get("description") or field.get("title") or key,
            "options": descriptions,
            "multiSelect": multiple,
            "isOther": field.get("custom", False),
        })
        native_fields[key] = (options, multiple)

    def convert(answers):
        content = {}
        for key, values in answers.items():
            options, multiple = native_fields[key]
            selected = [options.get(value, value) for value in values]
            content[key] = selected if multiple else selected[0]
        return content

    return questions, convert
