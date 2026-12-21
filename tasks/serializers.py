import os
from rest_framework import serializers
from django.contrib.auth import get_user_model
from .models import Task, TaskResource, TaskComment, TaskChecklistItem, TaskHistoryEvent
from projects.models import ProjectMember

User = get_user_model()


# --- допоміжний серіалізатор для користувачів ---
class UserMiniSerializer(serializers.ModelSerializer):
    """
    Міні-серіалізатор для вкладення об'єктів людей (Автора, Виконавця).
    """
    name = serializers.ReadOnlyField(source='get_full_name')

    class Meta:
        model = User
        fields = ['id', 'name', 'avatar']


# --- Допоміжні серіалізатори ---
class TaskResourceSerializer(serializers.ModelSerializer):
    # Додано поля для метаданих файлів
    file_size = serializers.SerializerMethodField()
    file_extension = serializers.SerializerMethodField()

    class Meta:
        model = TaskResource
        fields = ['id', 'task', 'comment', 'name', 'resource_type', 'file', 'url', 'file_size', 'file_extension', 'uploaded_by', 'created_at']
        read_only_fields = ['uploaded_by', 'created_at']

    def get_file_size(self, obj):
        if obj.file and hasattr(obj.file, 'size'):
            return obj.file.size
        return None

    def get_file_extension(self, obj):
        if obj.file and hasattr(obj.file, 'name'):
            return os.path.splitext(obj.file.name)[1].lower()
        return None


class TaskCommentSerializer(serializers.ModelSerializer):
    author_name = serializers.ReadOnlyField(source='author.get_full_name')
    author_avatar = serializers.ImageField(source='author.avatar', read_only=True)

    attachments = TaskResourceSerializer(many=True, read_only=True)

    class Meta:
        model = TaskComment
        fields = ['id', 'task', 'author', 'author_name', 'author_avatar', 'content', 'attachments', 'created_at']
        read_only_fields = ['author', 'created_at']


class TaskChecklistItemSerializer(serializers.ModelSerializer):
    """
    Серіалізатор для пунктів чекліста.
    """

    class Meta:
        model = TaskChecklistItem
        fields = ['id', 'task', 'content', 'is_completed']


class TaskHistoryEventSerializer(serializers.ModelSerializer):
    """
    Серіалізатор для історії подій (Audit Log).
    """
    actor = UserMiniSerializer(read_only=True)

    class Meta:
        model = TaskHistoryEvent
        fields = ['id', 'actor', 'action_type', 'changes', 'timestamp']


class TaskListSerializer(serializers.ModelSerializer):
    """
    Легкий серіалізатор для списку задач.
    Віддає лічильники замість вкладених масивів.
    """
    task_key = serializers.SerializerMethodField()
    assignee_name = serializers.ReadOnlyField(source='assignee.get_full_name')
    reporter_name = serializers.ReadOnlyField(source='reporter.get_full_name')
    project_name = serializers.ReadOnlyField(source='project.name')
    project_key = serializers.ReadOnlyField(source='project.key')
    assignee_avatar = serializers.ImageField(source='assignee.avatar', read_only=True)
    reporter_avatar = serializers.ImageField(source='reporter.avatar', read_only=True)

    # Використовує анотовані поля з бази даних
    comments_count = serializers.IntegerField(read_only=True)
    resources_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = Task
        fields = [
            'id', 'task_key', 'title', 'status', 'priority', 'task_type',
            'assignee_name', 'reporter_name',
            'project_name', 'project_key',
            'comments_count', 'resources_count',
            'sprint', 'estimated_hours', 'due_date','assignee_avatar',
            'reporter_avatar'
        ]

    def get_task_key(self, obj):
        return f"{obj.project.key}-{obj.id}"


class TaskDetailSerializer(serializers.ModelSerializer):
    """
    Важкий серіалізатор для конкретної задачі.
    Містить усі поля + вкладені коментарі та ресурси.
    """
    # Додано генерацію ключа
    task_key = serializers.SerializerMethodField()

    project_name = serializers.ReadOnlyField(source='project.name')
    project_key = serializers.ReadOnlyField(source='project.key')

    # Додано вкладені об'єкти користувачів для читання
    assignee_details = UserMiniSerializer(source='assignee', read_only=True)
    reporter_details = UserMiniSerializer(source='reporter', read_only=True)

    # Вкладені масиви
    comments = TaskCommentSerializer(many=True, read_only=True)
    resources = TaskResourceSerializer(many=True, read_only=True)
    checklist = TaskChecklistItemSerializer(source='checklist_items', many=True, read_only=True)

    class Meta:
        model = Task
        fields = [
            'id', 'task_key', 'title', 'description', 'status', 'priority', 'task_type',
            'assignee', 'assignee_details',
            'reporter', 'reporter_details',
            'project', 'project_name', 'project_key',
            'checklist', 'comments', 'resources',
            'sprint', 'estimated_hours', 'due_date', 'created_at', 'updated_at'
        ]

        read_only_fields = ['reporter', 'created_at', 'updated_at']

    def get_task_key(self, obj):
        return f"{obj.project.key}-{obj.id}"

    def validate(self, data):
        """
        БІЗНЕС-ВАЛІДАЦІЯ ДАНИХ (400 Bad Request):
        1. Перевіряє, чи є ASSIGNEE (Виконавець) учасником цього проєкту.
        2. Блокує переведення в Review/Done за наявності невиконаного чекліста.
        3. Блокує редагування завершеної (Done) задачі без попереднього відновлення.
        """
        # --- ЛОГІКА СТВОРЕННЯ (Create) ---
        if not self.instance:
            project = data.get('project')
            assignee = data.get('assignee')

            if assignee and project:
                is_assignee_member = ProjectMember.objects.filter(project=project, user=assignee).exclude(role=ProjectMember.ROLE_VIEWER).exists()
                is_assignee_owner = project.owner == assignee
                if not (is_assignee_member or is_assignee_owner):
                    raise serializers.ValidationError(
                        {"assignee": f"Користувач {assignee.email} не є учасником проєкту '{project.name}' або має роль спостерігача."}
                    )

        # --- ЛОГІКА РЕДАГУВАННЯ (Update) ---
        else:
            instance = self.instance
            new_status = data.get('status')

            # 1. ЗАХИСТ ЧЕКЛІСТІВ
            if new_status and new_status in [Task.STATUS_REVIEW, Task.STATUS_DONE] and new_status != instance.status:
                has_uncompleted_items = instance.checklist_items.filter(is_completed=False).exists()
                if has_uncompleted_items:
                    raise serializers.ValidationError(
                        {
                            "status": "Неможливо перевести задачу на перевірку або завершити її, поки є невиконані підзадачі (чекліст)."
                        }
                    )

            # 2. ЗАХИСТ "DONE" ЗАДАЧ (Immutability)
            if instance.status == Task.STATUS_DONE:
                if new_status == Task.STATUS_DONE or new_status is None:
                    raise serializers.ValidationError(
                        "Завершену задачу не можна редагувати. Спочатку відновіть її (змініть статус)."
                    )

            # 3. Перевірка нового виконавця на приналежність до проєкту
            new_assignee = data.get('assignee')
            if new_assignee:
                project = instance.project
                is_mem = ProjectMember.objects.filter(project=project, user=new_assignee).exclude(role=ProjectMember.ROLE_VIEWER).exists()
                is_own = project.owner == new_assignee
                if not (is_mem or is_own):
                    raise serializers.ValidationError(
                        {"assignee": f"Користувач {new_assignee.email} не є учасником проєкту або має роль спостерігача."}
                    )

        return data
