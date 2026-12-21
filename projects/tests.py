from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APITestCase

from projects.models import Project, ProjectMember

User = get_user_model()


class ProjectAPITests(APITestCase):

    def setUp(self):
        # Власник проєкту
        self.owner = User.objects.create_user(
            username='owner_user',
            email='owner@test.com',
            password='strongpassword123',
            first_name='Oleg',
            last_name='Owner',
        )
        # Учасник із роллю member
        self.dev = User.objects.create_user(
            username='dev_user',
            email='dev@test.com',
            password='strongpassword123',
            first_name='Ivan',
            last_name='Dev',
        )
        # Учасник із роллю viewer (тільки читання)
        self.viewer = User.objects.create_user(
            username='viewer_user',
            email='viewer@test.com',
            password='strongpassword123',
            first_name='Anna',
            last_name='Viewer',
        )
        # Сторонній користувач (не в команді)
        self.stranger = User.objects.create_user(
            username='stranger_user',
            email='stranger@test.com',
            password='strongpassword123',
            first_name='Max',
            last_name='Stranger',
        )

        self.project = Project.objects.create(
            name="Alpha Project",
            key="ALF",
            owner=self.owner,
        )
        ProjectMember.objects.create(
            project=self.project,
            user=self.owner,
            role=ProjectMember.ROLE_OWNER,
        )
        ProjectMember.objects.create(
            project=self.project,
            user=self.dev,
            role=ProjectMember.ROLE_MEMBER,
        )
        ProjectMember.objects.create(
            project=self.project,
            user=self.viewer,
            role=ProjectMember.ROLE_VIEWER,
        )

    def test_tc_api_002_stranger_cannot_see_or_modify_project(self):
        """TC-API-002 (Анти-IDOR): Сторонній користувач не бачить чужий проєкт і отримує 404."""
        self.client.force_authenticate(user=self.stranger)

        # 1. У списку проєктів порожньо
        list_resp = self.client.get('/api/v1/projects/')
        self.assertEqual(list_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(len(list_resp.data['results']), 0)

        # 2. Прямий запит деталей і спроба зміни повертають 404
        detail_url = f'/api/v1/projects/{self.project.id}/'
        get_resp = self.client.get(detail_url)
        patch_resp = self.client.patch(detail_url, {"name": "Hacked Name"})

        self.assertEqual(get_resp.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(patch_resp.status_code, status.HTTP_404_NOT_FOUND)

    def test_soft_delete_archives_project_and_hides_from_default_list(self):
        """Soft Delete: Видалення переводить проєкт у статус archived без фізичного видалення."""
        self.client.force_authenticate(user=self.owner)
        detail_url = f'/api/v1/projects/{self.project.id}/'

        delete_resp = self.client.delete(detail_url)
        self.assertEqual(delete_resp.status_code, status.HTTP_204_NO_CONTENT)

        # Запис зберігся в БД, але статус змінився на archived
        self.project.refresh_from_db()
        self.assertEqual(self.project.status, Project.STATUS_ARCHIVED)

        # За замовчуванням архівний проєкт прихований у списку
        default_list = self.client.get('/api/v1/projects/')
        self.assertEqual(len(default_list.data['results']), 0)

        # Із параметром show_archived=true проєкт доступний
        archived_list = self.client.get('/api/v1/projects/?show_archived=true')
        self.assertEqual(len(archived_list.data['results']), 1)
        self.assertEqual(archived_list.data['results'][0]['id'], self.project.id)

    def test_rbac_member_and_viewer_cannot_edit_or_manage_project(self):
        """RBAC: member та viewer мають доступ на читання (200), але отримують 403 на зміну налаштувань."""
        detail_url = f'/api/v1/projects/{self.project.id}/'
        add_member_url = f'/api/v1/projects/{self.project.id}/add_member/'

        for non_owner in (self.dev, self.viewer):
            self.client.force_authenticate(user=non_owner)

            # Читання дозволено
            get_resp = self.client.get(detail_url)
            self.assertEqual(get_resp.status_code, status.HTTP_200_OK)

            # Редагування, видалення та додавання учасників заборонені -> 403
            patch_resp = self.client.patch(detail_url, {"name": "Unauthorized Rename"})
            delete_resp = self.client.delete(detail_url)
            add_resp = self.client.post(
                add_member_url,
                {"email": self.stranger.email, "role": ProjectMember.ROLE_MEMBER},
            )

            self.assertEqual(patch_resp.status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(delete_resp.status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(add_resp.status_code, status.HTTP_403_FORBIDDEN)

        # Власник може редагувати проєкт і додавати учасників
        self.client.force_authenticate(user=self.owner)
        owner_patch = self.client.patch(detail_url, {"name": "Alpha Project Updated"})
        owner_add = self.client.post(
            add_member_url,
            {"email": self.stranger.email, "role": ProjectMember.ROLE_MEMBER},
        )
        self.assertEqual(owner_patch.status_code, status.HTTP_200_OK)
        self.assertEqual(owner_add.status_code, status.HTTP_201_CREATED)

    def test_tc_api_011_remove_member_access(self):
        """TC-API-011: Видалення учасника (Team Management) одразу закриває доступ до проєкту."""
        url_remove = f'/api/v1/projects/{self.project.id}/remove_member/{self.dev.id}/'
        self.client.force_authenticate(user=self.owner)
        response_remove = self.client.delete(url_remove)

        self.assertIn(response_remove.status_code, [status.HTTP_200_OK, status.HTTP_204_NO_CONTENT])

        url_get = f'/api/v1/projects/{self.project.id}/'
        self.client.force_authenticate(user=self.dev)
        response_get = self.client.get(url_get)

        self.assertEqual(response_get.status_code, status.HTTP_404_NOT_FOUND)
