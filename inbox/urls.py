from django.urls import path

from . import views

app_name = 'inbox'

urlpatterns = [
    path('', views.inbox_list, name='list'),
    path('compose/', views.inbox_compose, name='compose'),
    path('settings/', views.inbox_settings, name='settings'),
    path('settings/disconnect/', views.inbox_disconnect, name='disconnect'),
    path('not-connected/', views.inbox_not_connected, name='not_connected'),
    path('sync/', views.inbox_sync, name='sync'),
    path('bulk/', views.inbox_bulk_action, name='bulk_action'),
    path('folders/create/', views.inbox_folder_create, name='folder_create'),
    path('folders/<int:pk>/delete/', views.inbox_folder_delete, name='folder_delete'),
    path('<int:pk>/', views.inbox_detail, name='detail'),
    path('<int:pk>/reply/', views.inbox_reply, name='reply'),
    path('<int:pk>/toggle-read/', views.inbox_toggle_read, name='toggle_read'),
    path('<int:pk>/toggle-star/', views.inbox_toggle_star, name='toggle_star'),
    path('<int:pk>/delete/', views.inbox_delete, name='delete'),
    path('<int:pk>/link/', views.inbox_link_contact, name='link_contact'),
    path('attachment/<int:pk>/', views.inbox_attachment, name='attachment'),
    path('autocomplete/', views.inbox_autocomplete, name='autocomplete'),
]
