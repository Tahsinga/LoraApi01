"""
URL configuration for config project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconfInsufficient main stock. Available: 49.958. Add received stock in Update main stock first
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
import logging

from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path
from loraApi.fiscal_reports import tax_reports_page
from loraApi.views import product_sales_page, bandwidth_usage, branch_settings_page, case_links_page, pos_users_page, sales_reports_page, branch_restore_page, cancellation_history, deleted_products_page, renamed_products_page, favicon, health_check, index, main_stock, movement_adjustments_page, product_movement_history, product_stock_matrix, stock_transfer_history_page, user_management

logger = logging.getLogger(__name__)


class AuditLoginView(auth_views.LoginView):
    def form_invalid(self, form):
        username = self.request.POST.get('username', '').strip()
        logger.warning(
            'Login rejected: username=%s errors=%s',
            username,
            form.errors.as_json(),
        )
        return super().form_invalid(form)

    def form_valid(self, form):
        user = form.get_user()
        logger.info(
            'Login accepted: username=%s is_active=%s is_staff=%s is_superuser=%s',
            user.get_username(),
            user.is_active,
            user.is_staff,
            user.is_superuser,
        )
        return super().form_valid(form)


urlpatterns = [
    path('', index, name='dashboard'),
    path('health', health_check, name='health_check_root'),
    path('health/', health_check, name='health_check_root_slash'),
    path('stock/', main_stock, name='main_stock_page'),
    path('stock/settings/', branch_settings_page, name='branch_settings_page'),
    path('products/case-links/', case_links_page, name='case_links_page'),
    path('tax-reports/', tax_reports_page, name='tax_reports_page'),
    path('pos-users/', pos_users_page, name='pos_users_page'),
    path('sales/reports/', sales_reports_page, name='sales_reports_page'),
    path('stock/transfers/history/', stock_transfer_history_page, name='stock_transfer_history_page'),
    path('stock/product-matrix/', product_stock_matrix, name='product_stock_matrix'),
    path('products/deleted/', deleted_products_page, name='deleted_products_page'),
    path('products/renamed/', renamed_products_page, name='renamed_products_page'),
    path('stock/restore/', branch_restore_page, name='branch_restore_page'),
    path('sales/products/', product_sales_page, name='product_sales_page'),
    path('stock/movements/history/', product_movement_history, name='product_movement_history_page'),
    path('stock/movement-adjustments/', movement_adjustments_page, name='movement_adjustments_page'),
    path('bandwidth/', bandwidth_usage, name='bandwidth_usage_page'),
    path('history/', cancellation_history, name='cancellation_history_page'),
    path('login/', AuditLoginView.as_view(template_name='loraApi/login.html'), name='login'),
    path('logout/', auth_views.LogoutView.as_view(), name='logout'),
    path('users/', user_management, name='user_management'),
    path('favicon.ico', favicon, name='favicon'),
    path('admin/', admin.site.urls),
    path('api/', include('loraApi.urls')),
]
