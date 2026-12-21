import django_filters
from rest_framework import viewsets, permissions, status, filters
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.exceptions import PermissionDenied, ValidationError
from django_filters.rest_framework import DjangoFilterBackend
from django.db.models import Q, Count

from projects.models import ProjectMember
from .models import Task, TaskComment, TaskResource, TaskChecklistItem, TaskHistoryEvent
from .serializers import (
    TaskListSerializer, TaskDetailSerializer, TaskCommentSerializer,
    TaskResourceSerializer, TaskChecklistItemSerializer, TaskHistoryEventSerializer
)
from .permissions import IsAuthorOrProjectOwnerOrAdmin, CanEditTask
from Core.pagination import CoreCursorPagination

class HistoryCursorPagination(CoreCursorPagination):
    """
    Пагінація спеціально для Audit Log, оскільки там використовується timestamp, а не created_at.
    """
    ordering = '-timestamp'

# --- КЛАС ФІЛЬТРАЦІЇ ---
class TaskFilter(django_filters.FilterSet):
    """
    Кастомний фільтр для підтримки діапазонів дат.
    """
    due_date_after = django_filters.DateTimeFilter(field_name='due_date', lookup_expr='gte')
    due_date_before = django_filters.DateTimeFilter(field_name='due_date', lookup_expr='lte')
    # фільтрація за конкретною датою без урахування часу
    due_date = django_filters.DateFilter(field_name='due_date', lookup_expr='date')

    class Meta:
        model = Task
        fields = ['project', 'status', 'priority', 'assignee', 'reporter', 'task_type']


class TaskViewSet(viewsets.ModelViewSet):
    """
    CRUD для задач.
    GET /tasks/ -> Всі задачі (з моїх проєктів).
    POST /tasks/ -> Створити.
    """

    permission_classes = [permissions.IsAuthenticated, CanEditTask]
    pagination_class = CoreCursorPagination

    # --- ПІДКЛЮЧАЄ ФІЛЬТРИ ---
    filter_backends = [
        DjangoFilterBackend,  # <--- Дозволяє фільтрувати по полях (?status=done)
        filters.SearchFilter,  # <--- Дозволяє шукати текстом (?search=bug)
        filters.OrderingFilter  # <--- Дозволяє сортувати (?ordering=-created_at)
    ]

    # 1. Пошук (Search)
    search_fields = ['title', 'description']

    # 2. Сортування (Ordering)
    ordering_fields = ['priority', 'due_date', 'created_at']

    # 3. Фільтрація по полях (Filtering)
    # Підключено кастомний клас фільтрів замість filterset_fields
    filterset_class = TaskFilter

    def get_serializer_class(self):
        """
        Динамічний вибір серіалізатора для оптимізації Payload.
        """
        if self.action == 'list':
            return TaskListSerializer

        # Для action = 'retrieve' (GET /tasks/{id}/), 'create', 'update', 'partial_update'
        return TaskDetailSerializer

    def get_queryset(self):
        # Показує тільки задачі з проєктів де користувач є учасником.
        # Адмін бачить все.
        user = self.request.user
        qs = Task.objects.select_related('project', 'assignee', 'reporter')

        if not (user.is_staff or user.is_superuser):
            qs = qs.filter(
                Q(project__members__user=user) | Q(project__owner=user)
            ).distinct()

        # Анотує кількість коментарів та вкладень на рівні БД (1 SQL запит)
        qs = qs.annotate(
            comments_count=Count('comments', distinct=True),
            resources_count=Count('resources', distinct=True)
        )
        return qs

    def perform_create(self, serializer):

        user = self.request.user
        project = serializer.validated_data['project']

        # Перевірка прав створення: Адмін, Власник або учасник із роллю не viewer
        if not (user.is_staff or user.is_superuser):
            is_owner = project.owner == user
            is_contributor = ProjectMember.objects.filter(
                project=project,
                user=user
            ).exclude(role=ProjectMember.ROLE_VIEWER).exists()

            if not (is_owner or is_contributor):
                raise PermissionDenied(
                    "Ви не маєте прав створювати задачі в цьому проєкті."
                )

        # Автоматично ставить поточного юзера як Автора (Reporter)
        instance = serializer.save(reporter=user)

        # Створено перший запис в історії
        TaskHistoryEvent.objects.create(
            task=instance,
            actor=user,
            action_type="task_created",
            changes={"status": {"old_value": None, "new_value": instance.status}}
        )

    def perform_update(self, serializer):
        """
        Реалізовано Audit Log: порівнює стан 'до' і 'після' збереження.
        """
        instance = serializer.instance

        # 1. Зафіксовано старий стан
        old_status = instance.status
        old_priority = instance.priority
        old_assignee = instance.assignee.email if instance.assignee else None

        # 2. Збережено оновлення
        updated_instance = serializer.save()

        # 3. Сформовано JSON змін
        changes = {}
        if old_status != updated_instance.status:
            changes['status'] = {'old_value': old_status, 'new_value': updated_instance.status}

        if old_priority != updated_instance.priority:
            changes['priority'] = {'old_value': old_priority, 'new_value': updated_instance.priority}

        new_assignee = updated_instance.assignee.email if updated_instance.assignee else None
        if old_assignee != new_assignee:
            changes['assignee'] = {'old_value': old_assignee, 'new_value': new_assignee}

        # 4. Записано подію в історію, якщо є зміни
        if changes:
            TaskHistoryEvent.objects.create(
                task=updated_instance,
                actor=self.request.user,
                action_type="task_updated",
                changes=changes
            )

    def perform_destroy(self, instance):
        """
        Розумне видалення (Smart Delete):
        1. Ніхто не видаляє 'Done' (Історія).
        2. Project Owner може видаляти будь-які активні задачі.
        3. Reporter (Автор) може видалити задачу, ТІЛЬКИ якщо вона ще в 'to_do'.
        """
        user = self.request.user
        project_owner = instance.project.owner

        # Визначає ролі
        is_reporter = instance.reporter == user
        is_owner = user == project_owner
        is_admin = user.is_staff or user.is_superuser

        # --- 1. ПЕРЕВІРКА ЦІЛІСНОСТІ (History Protection) ---
        # Якщо статус 'done' видаляти не можна нікому.
        if instance.status == Task.STATUS_DONE:
            raise PermissionDenied(
                "Заборонено видаляти завершену задачу. Це порушує цілісність історії."
            )

        # --- 2. ЛОГІКА ВЛАСНИКА (Super Access) ---
        # Власник проєкту може видалити задачу в будь-якому статусі (крім Done)
        if is_owner or is_admin:
            instance.delete()
            return

        # --- 3. ЛОГІКА АВТОРА (Mistake Correction) ---
        # Автор може виправити помилку тільки поки задача не пішла в роботу
        if is_reporter:
            if instance.status == Task.STATUS_TODO:
                instance.delete()
                return
            else:
                raise PermissionDenied(
                    "Ви не можете видалити цю задачу, бо робота над нею вже почалася (статус не 'To Do'). Зверніться до менеджера."
                )

        # --- 4. ВСІ ІНШІ ---
        raise PermissionDenied("У вас недостатньо прав для видалення цієї задачі.")


class TaskCommentViewSet(viewsets.ModelViewSet):
    """
    CRUD для коментарів задачі.
    GET /comments/?task=5 -> Отримати коментарі конкретної задачі.
    POST /comments/ -> Створити коментар.
    """
    serializer_class = TaskCommentSerializer
    # Підключає базову перевірку токена + кастомну логіку (Автор/Власник/Адмін)
    permission_classes = [permissions.IsAuthenticated, IsAuthorOrProjectOwnerOrAdmin]
    pagination_class = CoreCursorPagination

    # Підключення фільтрів
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_fields = ['task']  # Дозволяє фільтрувати по ID задачі
    ordering_fields = ['created_at']

    # Налаштування get_queryset (Безпека)
    def get_queryset(self):
        user = self.request.user

        # Адмін бачить всі коментарі
        if user.is_staff or user.is_superuser:
            return TaskComment.objects.all()

        # Звичайний юзер бачить тільки ті, де він учасник проєкту АБО власник проєкту
        return TaskComment.objects.filter(
            Q(task__project__members__user=user) | Q(task__project__owner=user)
        ).distinct()

    # Налаштування perform_create
    def perform_create(self, serializer):
        user = self.request.user
        task = serializer.validated_data['task']

        # Перевірка: чи має цей юзер доступ до цієї задачі?
        if not (user.is_staff or user.is_superuser):
            is_member = task.project.members.filter(user=user).exclude(role='viewer').exists()
            is_owner = task.project.owner == user
            if not (is_member or is_owner):
                raise PermissionDenied("Ви не можете коментувати задачу з проєкту, до якого не маєте доступу.")

        # Зберігає коментар, примусово встановлюючи автора (захист від підробки)
        serializer.save(author=user)


class TaskResourceViewSet(viewsets.ModelViewSet):
    """
    CRUD для файлів/ресурсів задачі.
    GET /resources/?task=5 -> Отримати файли конкретної задачі.
    POST /resources/ -> Завантажити файл.
    """
    serializer_class = TaskResourceSerializer
    permission_classes = [permissions.IsAuthenticated, IsAuthorOrProjectOwnerOrAdmin]
    pagination_class = CoreCursorPagination

    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_fields = ['task']
    ordering_fields = ['created_at']

    def get_queryset(self):
        user = self.request.user
        if user.is_staff or user.is_superuser:
            return TaskResource.objects.all()

        return TaskResource.objects.filter(
            Q(task__project__members__user=user) | Q(task__project__owner=user)
        ).distinct()

    def perform_create(self, serializer):
        user = self.request.user
        task = serializer.validated_data['task']

        # Перевірка доступу до задачі
        if not (user.is_staff or user.is_superuser):
            is_member = task.project.members.filter(user=user).exclude(role='viewer').exists()
            is_owner = task.project.owner == user
            if not (is_member or is_owner):
                raise PermissionDenied("Ви не можете завантажувати файли до задачі з чужого проєкту.")

        # --- Автоматичне заповнення назви ---
        name = serializer.validated_data.get('name', '').strip()

        # Якщо фронт не передав назву (або передав порожню)
        if not name:
            resource_type = serializer.validated_data.get('resource_type')

            if resource_type == 'file' and 'file' in serializer.validated_data:
                # Береться оригінальна назва файлу (напр. "test_file.txt")
                name = serializer.validated_data['file'].name
            elif resource_type == 'url' and 'url' in serializer.validated_data:
                # Якщо це посилання, просто записується сам URL як назва
                name = serializer.validated_data['url']

        # Зберігає ресурс, примусово встановлюючи автора та сформовану назву
        serializer.save(uploaded_by=user, name=name)


class IsTaskParticipant(permissions.BasePermission):
    """
    Кастомний дозвіл для чеклістів.
    - Читання (GET): дозволено всім, хто пройшов get_queryset.
    - Зміна (PUT/PATCH/DELETE): Адмін, Власник проєкту, Автор або Виконавець (крім viewer).
    """

    def has_object_permission(self, request, view, obj):
        if request.method in permissions.SAFE_METHODS:
            return True

        user = request.user

        # 1. Адмінам та Власнику проєкту можна все
        if user.is_staff or user.is_superuser or obj.task.project.owner == user:
            return True

        # 2. Захист на випадок пониження ролі до viewer
        is_viewer = ProjectMember.objects.filter(
            project=obj.task.project,
            user=user,
            role=ProjectMember.ROLE_VIEWER
        ).exists()
        if is_viewer:
            return False

        # 3. Автору та Виконавцю задачі можна змінювати пункти чекліста
        is_reporter = obj.task.reporter == user
        is_assignee = obj.task.assignee == user

        return is_reporter or is_assignee


class TaskChecklistViewSet(viewsets.ModelViewSet):
    """
    CRUD для пунктів чекліста.
    """
    serializer_class = TaskChecklistItemSerializer
    permission_classes = [permissions.IsAuthenticated, IsTaskParticipant]

    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_fields = ['task']
    ordering_fields = ['created_at']

    def get_queryset(self):
        user = self.request.user
        if user.is_staff or user.is_superuser:
            return TaskChecklistItem.objects.all()

        return TaskChecklistItem.objects.filter(
            Q(task__project__members__user=user) | Q(task__project__owner=user)
        ).distinct()

    def perform_create(self, serializer):
        user = self.request.user
        task = serializer.validated_data['task']

        if not (user.is_staff or user.is_superuser):
            is_member = task.project.members.filter(user=user).exclude(role='viewer').exists()
            is_owner = task.project.owner == user
            if not (is_member or is_owner):
                raise PermissionDenied("Ви не можете додавати чеклісти до цієї задачі.")

        serializer.save()


class TaskHistoryViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Тільки читання журналу подій задачі.
    GET /history/?task=5 -> Отримати історію.
    """
    serializer_class = TaskHistoryEventSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = HistoryCursorPagination

    filter_backends = [DjangoFilterBackend]
    filterset_fields = ['task']

    def get_queryset(self):
        user = self.request.user
        if user.is_staff or user.is_superuser:
            return TaskHistoryEvent.objects.all()

        return TaskHistoryEvent.objects.filter(
            Q(task__project__members__user=user) | Q(task__project__owner=user)
        ).distinct()