from rest_framework import permissions
from rest_framework.exceptions import PermissionDenied
from projects.models import ProjectMember

class CanEditTask(permissions.BasePermission):
    """
    Права на редагування існуючої задачі (PUT/PATCH).
    - Читання (GET): дозволено всім, хто пройшов get_queryset.
    - Видалення (DELETE): делегується в TaskViewSet.perform_destroy (Smart Delete).
    - Зміна (PUT/PATCH): Адмін, Власник проєкту, Автор або Виконавець (крім viewer).
    """

    def has_object_permission(self, request, view, obj):
        if request.method in permissions.SAFE_METHODS or request.method == 'DELETE':
            return True

        user = request.user
        if user.is_staff or user.is_superuser or obj.project.owner == user:
            return True

        # Захист на випадок, якщо користувача понизили до viewer
        is_viewer = ProjectMember.objects.filter(
            project=obj.project,
            user=user,
            role=ProjectMember.ROLE_VIEWER
        ).exists()
        if is_viewer:
            raise PermissionDenied("Спостерігач (viewer) має доступ лише для читання.")

        is_reporter = obj.reporter == user
        is_assignee = obj.assignee == user

        if not (is_reporter or is_assignee):
            raise PermissionDenied("Ви не маєте прав редагувати цю задачу.")

        if is_assignee and not is_reporter:
            if 'title' in request.data and request.data.get('title') != obj.title:
                raise PermissionDenied(
                    "Виконавець може змінювати тільки статус. Зверніться до автора для зміни умов."
                )

            if 'description' in request.data and (request.data.get('description') or '') != (obj.description or ''):
                raise PermissionDenied(
                    "Виконавець може змінювати тільки статус. Зверніться до автора для зміни умов."
                )

            if 'assignee' in request.data:
                incoming_assignee = request.data.get('assignee')
                normalized_incoming = None if incoming_assignee in (None, '') else str(incoming_assignee)
                normalized_current = None if obj.assignee_id is None else str(obj.assignee_id)

                if normalized_incoming != normalized_current:
                    raise PermissionDenied(
                        "Виконавець не має права перепризначати задачу. Зверніться до менеджера."
                    )

        return True

class IsAuthorOrProjectOwnerOrAdmin(permissions.BasePermission):
    """
    Кастомний дозвіл для Коментарів та Ресурсів (Файлів):
    - Читання (GET): Дозволено всім (фільтрація відбувається в get_queryset).
    - Редагування (PUT/PATCH): Дозволено ТІЛЬКИ автору об'єкта.
    - Видалення (DELETE): Дозволено Автору, Адміну, Власнику проєкту.
    """

    def has_object_permission(self, request, view, obj):
        # 1. Читання дозволено всім (хто зміг отримати об'єкт через get_queryset)
        if request.method in permissions.SAFE_METHODS:
            return True

        # Визначає хто є автором об'єкта.
        # У TaskComment це поле 'author', а у TaskResource — 'uploaded_by'.
        object_author = getattr(obj, 'author', None) or getattr(obj, 'uploaded_by', None)

        # 2. Редагування (PUT, PATCH) - ТІЛЬКИ АВТОР
        if request.method in ['PUT', 'PATCH']:
            return request.user == object_author

        # 3. Видалення (DELETE) - Автор
        if request.method == 'DELETE':

            # Перевірка на Адміна
            if request.user.is_staff or request.user.is_superuser:
                return True

            # Перевірка на Автора коментаря/файлу
            if request.user == object_author:
                return True

            # Перевірка на Власника проєкту (дістає до нього через зв'язок obj -> task -> project)
            if request.user == obj.task.project.owner:
                return True

            return False

        return False